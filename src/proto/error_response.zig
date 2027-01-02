//! `ErrorResponse` and `NoticeResponse` bodies.
//!
//! `E` and `N` carry the same body: a sequence of a field code byte and a
//! null-terminated value, ended by a zero byte. Fields can arrive in any order,
//! each at most once, and the protocol says a frontend ignores a code it does
//! not know — so this yields the raw code and leaves the meaning to the caller.
//!
//! What arrives is not necessarily one kind of failure: `NoticeResponse` is the
//! same format for a notice, a warning, or a server-side log line, and a
//! decision about which of those is fatal belongs above this layer.

const std = @import("std");
const testing = std.testing;

const atoi = @import("stdx").fmt.atoi;

const fixtures = @import("fixtures.zig").backend;
const messages = @import("messages.zig");
const sqlstate = @import("sqlstate.zig");
const wire = @import("wire.zig");

pub const Field = struct {
    /// The code byte, exactly as sent. `kind` names it when this library knows
    /// it, which is not a condition for keeping it.
    code: u8,

    /// The value bytes, borrowed from the message body.
    value: []const u8,

    pub fn kind(self: *const Field) messages.ErrorField {
        return .fromByte(self.code);
    }

    /// The code, when this field carries one.
    ///
    /// A field of the right kind with the wrong length is a malformed message,
    /// so this says null rather than inventing a code.
    pub fn state(self: Field) ?sqlstate.SqlState {
        if (self.kind() != .code) return null;
        return sqlstate.SqlState.fromSlice(self.value);
    }

    /// The value as an integer, for the `P` and `L` fields.
    ///
    /// Those fields are plain decimal ASCII, so no sign and no base prefix: a
    /// `+`, a `-`, or a space is `error.InvalidCharacter`, and a value too
    /// large for `u32` is `error.Overflow`. `std.fmt.parseInt` takes all of
    /// those, which would turn a server bug into a position.
    pub fn number(self: *const Field) error{ InvalidCharacter, Overflow }!u32 {
        return atoi(u32, self.value);
    }
};

pub const Iterator = struct {
    reader: wire.Reader,

    pub const Error = wire.Error;

    pub fn init(body: []const u8) Iterator {
        return .{ .reader = .init(body) };
    }

    /// The next field, or null at the terminating zero.
    ///
    /// A body that runs out before the terminator is an error: the frame said
    /// there were more bytes than the field list accounts for.
    pub fn next(self: *Iterator) Error!?Field {
        const code = wire.peek(&self.reader) orelse return error.UnexpectedEof;
        _ = try self.reader.skip(1);
        if (code == 0) return null;

        return .{ .code = code, .value = try wire.takeString(&self.reader) };
    }
};

/// An `ErrorResponse` or `NoticeResponse` body.
pub fn fields(body: []const u8) Iterator {
    return .init(body);
}

test "the three fields every error has" {
    const body = fixtures.hex("error_response.missing_table");
    var it = fields(body);

    const severity = (try it.next()).?;
    try testing.expectEqual(messages.ErrorField.severity, severity.kind());
    try testing.expectEqualStrings("ERROR", severity.value);

    // PostgreSQL puts the unlocalized severity before the code.
    const unlocalized = (try it.next()).?;
    try testing.expectEqual(messages.ErrorField.severity_unlocalized, unlocalized.kind());
    try testing.expectEqualStrings("ERROR", unlocalized.value);

    const code = (try it.next()).?;
    try testing.expectEqual(messages.ErrorField.code, code.kind());
    try testing.expectEqualStrings("42P01", code.value);

    const message = (try it.next()).?;
    try testing.expectEqual(messages.ErrorField.message, message.kind());
    try testing.expectEqualStrings("relation \"no_such_table\" does not exist", message.value);

    // The server follows with P, F, L, and R; they are real fields, not the
    // terminator.
    var rest: usize = 0;
    while (try it.next()) |_| rest += 1;
    try testing.expect(rest >= 4);
}

test "a code this library does not name is still a field" {
    // The registry is open past what the docs define, and dropping the field
    // would be worse than carrying a byte nobody reads. The code survives the
    // conversion, so a caller's switch reaches its else arm instead of a
    // different field's. No server sends an unknown code, so this stays a
    // constructed body.
    const body = "Z" ++ "something new\x00" ++ "\x00";
    var it = fields(body);

    const field = (try it.next()).?;
    try testing.expectEqual(@as(u8, 'Z'), field.code);
    try testing.expectEqual(@as(u8, 'Z'), @backingInt(field.kind()));
    try testing.expectEqualStrings("something new", field.value);
}

test "a position is a number, and text that is not one says so" {
    var it = fields(fixtures.hex("error_response.syntax_error"));
    var position: ?Field = null;
    var message: ?Field = null;
    while (try it.next()) |field| {
        switch (field.kind()) {
            .position => position = field,
            .message => message = field,
            else => {},
        }
    }

    try testing.expectEqual(@as(u32, 12), try position.?.number());
    try testing.expectError(error.InvalidCharacter, message.?.number());
}

test "a field value takes digits and nothing else" {
    // The protocol sends a plain decimal, so the things std.fmt.parseInt
    // would accept by accident are the ones worth refusing: a sign, a space,
    // and a number too large for the type the caller asked for.
    const cases = [_]struct { value: []const u8, want: anyerror!u32 }{
        .{ .value = "15", .want = 15 },
        .{ .value = "+15", .want = error.InvalidCharacter },
        .{ .value = "-15", .want = error.InvalidCharacter },
        .{ .value = " 15", .want = error.InvalidCharacter },
        .{ .value = "15 ", .want = error.InvalidCharacter },
        .{ .value = "1_5", .want = error.InvalidCharacter },
        .{ .value = "", .want = error.InvalidCharacter },
        .{ .value = "4294967296", .want = error.Overflow },
        // A leading zero is not a difference in value, and the server has no
        // reason to send one, so it parses rather than failing.
        .{ .value = "007", .want = 7 },
    };

    for (cases) |case| {
        const field: Field = .{ .code = 'P', .value = case.value };
        try testing.expectEqual(case.want, field.number());
    }
}

test "a field yields its SQLSTATE" {
    var it = fields(fixtures.hex("error_response.unique_violation"));
    var code: ?Field = null;
    while (try it.next()) |field| {
        if (field.kind() == .code) {
            code = field;
            break;
        }
    }
    try testing.expectEqual(sqlstate.SqlState.unique_violation, code.?.state().?);

    // A field that is not the code has no state, even if it looks like one.
    const message: Field = .{ .code = 'M', .value = "23505" };
    try testing.expectEqual(@as(?sqlstate.SqlState, null), message.state());
}

test "the terminator alone is no fields" {
    // No server sends a field list with no fields; keep the literal.
    var it = fields("\x00");
    try testing.expectEqual(@as(?Field, null), try it.next());
}

test "a body with no terminator is truncated" {
    var it = fields("S" ++ "ERROR\x00");
    _ = try it.next();
    try testing.expectError(error.UnexpectedEof, it.next());
}

test "an empty body is truncated, not empty" {
    // Every message of this kind ends with a zero byte, so zero bytes total
    // means the frame was cut short.
    var it = fields("");
    try testing.expectError(error.UnexpectedEof, it.next());
}

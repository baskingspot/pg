#!/usr/bin/env python3
"""Capture backend message bodies from a temporary local PostgreSQL server.

The server listens only on a Unix socket in a temporary directory. No external
database is used. The txtar archive goes to stdout; the other messages go to
stderr. The capture needs initdb, pg_ctl, and postgres from PostgreSQL 18.6 or
newer, whose protocol 3.2 exercises the long BackendKeyData key.
"""

import argparse
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile

COMMENT = """\
Backend message bodies captured from a local PostgreSQL 18.6 server.

No external database was used. Every section is one message body in hex,
without its tag byte or length field; whitespace is ignored. Empty sections are
the captured empty bodies of messages that carry none.

Captured by tools/capture-backend-fixtures.py against a temporary local cluster
(--no-locale, UTF-8, Unix socket only). Regenerate with:

    python3 tools/capture-backend-fixtures.py --bindir /path/to/postgresql-18.6/bin \\
        > src/proto/fixtures/backend.txtar

The values in BackendKeyData, AuthenticationMD5Password, and
NotificationResponse include the server's process id and random bytes, so a
fresh capture can differ in those sections.

Sections and the SQL or startup exchange that produced them:
  authentication.ok                 trust startup
  authentication.cleartext          password authentication
  authentication.md5                md5 authentication
  authentication.sasl               scram-sha-256 authentication
  backend_key_data.v3_0             protocol 3.0 startup (4-byte key)
  backend_key_data.v3_2             protocol 3.2 startup (32-byte key)
  negotiate_protocol_version        3.2 startup with an unknown _pq_.foo option
  parameter_status.server_version   startup ParameterStatus
  ready_for_query.idle              startup ReadyForQuery
  parse_complete                    Parse
  bind_complete                     Bind
  close_complete                    Close
  no_data                           Describe a statement with no result columns
  empty_query_response              simple query ;
  portal_suspended                  Execute with a one-row limit
  copy_done                         COPY TO STDOUT
  command_complete.select_one       SELECT 1;
  data_row.one_null                 SELECT 'one'::text, NULL::text;
  data_row.one_null_z               SELECT 'one'::text, NULL::text, 'z'::text;
  row_description.id                SELECT 1::int4 AS id;
  parameter_description.two_params  Parse and Describe SELECT $1::int4, $2::text
  copy_out_response.text            COPY (SELECT 1, 2) TO STDOUT;
  copy_out_response.binary          COPY (SELECT 1, 2) TO STDOUT WITH (FORMAT binary);
  copy_in_response                  COPY copy_t FROM STDIN;
  copy_both_response                START_REPLICATION in physical replication mode
  copy_data.text                    COPY (SELECT 1, 2) TO STDOUT;
  function_call_response            FunctionCall current_database()
  notification_response             LISTEN chan; NOTIFY chan, 'payload';
  notice_response                   DO $$ BEGIN RAISE NOTICE 'hello'; END $$;
  error_response.division_by_zero   SELECT 1 / 0;
  error_response.missing_table      SELECT * FROM no_such_table;
  error_response.syntax_error       SELECT FROM;
  error_response.unique_violation   duplicate primary key INSERT
"""


def recv_exact(sock, n):
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise EOFError(f"connection closed after {len(data)} of {n} bytes")
        data += chunk
    return data


def read_frame(sock):
    tag = recv_exact(sock, 1)
    (length,) = struct.unpack("!I", recv_exact(sock, 4))
    if length < 4:
        raise ValueError(f"invalid frame length {length}")
    return tag, recv_exact(sock, length - 4)


def send_message(sock, tag, body):
    sock.sendall(tag + struct.pack("!I", len(body) + 4) + body)


def send_startup(sock, version, params):
    body = struct.pack("!I", (version[0] << 16) | version[1])
    for name, value in params.items():
        body += name.encode() + b"\0" + value.encode() + b"\0"
    body += b"\0"
    sock.sendall(struct.pack("!I", len(body) + 4) + body)


def open_connection(path, version=(3, 0), params=None, stop_after=None):
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3)
    sock.connect(path)
    if params is None:
        params = {"user": "postgres", "database": "postgres"}
    send_startup(sock, version, params)
    frames = []
    while True:
        tag, body = read_frame(sock)
        frames.append((tag, body))
        if stop_after is not None and tag == stop_after:
            break
        if stop_after is None and tag == b"Z":
            break
    return sock, frames


def simple_query(sock, sql):
    send_message(sock, b"Q", sql.encode() + b"\0")
    frames = []
    while True:
        tag, body = read_frame(sock)
        frames.append((tag, body))
        if tag == b"Z":
            break
    return frames


def one_frame(frames, tag):
    for frame_tag, body in frames:
        if frame_tag == tag:
            return body
    raise LookupError(f"no {tag!r} frame in {[tag for tag, _ in frames]}")


def all_frames(frames, tag):
    return [body for frame_tag, body in frames if frame_tag == tag]


def data_row_values(body):
    (count,) = struct.unpack("!H", body[:2])
    offset = 2
    values = []
    for _ in range(count):
        (length,) = struct.unpack("!i", body[offset : offset + 4])
        offset += 4
        if length == -1:
            values.append(None)
        else:
            values.append(body[offset : offset + length])
            offset += length
    if offset != len(body):
        raise ValueError("DataRow has trailing bytes")
    return values


def hex_section(name, body, lines):
    lines.append(f"-- {name} --")
    if body:
        width = 16
        for offset in range(0, len(body), width):
            lines.append(body[offset : offset + width].hex())


def capture(bindir):
    initdb = os.path.join(bindir, "initdb")
    pg_ctl = os.path.join(bindir, "pg_ctl")
    for binary in (initdb, pg_ctl, os.path.join(bindir, "postgres")):
        if not os.access(binary, os.X_OK):
            raise SystemExit(f"missing PostgreSQL binary: {binary}")

    work = tempfile.mkdtemp(prefix="pg-fixtures.")
    data_dir = os.path.join(work, "data")
    socket_dir = os.path.join(work, "socket")
    os.makedirs(socket_dir)
    port = 55432
    started = False
    captures = {}

    try:
        subprocess.run(
            [
                initdb,
                "-D", data_dir,
                "-U", "postgres",
                "--auth=trust",
                "--no-locale",
                "--encoding=UTF8",
                "--no-sync",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        options = (
            f"-c listen_addresses='' "
            f"-c unix_socket_directories='{socket_dir}' "
            f"-c port={port} "
            f"-c fsync=off "
            f"-c synchronous_commit=off "
            f"-c full_page_writes=off "
            f"-c shared_buffers=8MB "
            f"-c max_connections=16 "
            f"-c work_mem=1MB "
            f"-c lc_messages=C "
            f"-c wal_level=replica "
            f"-c max_wal_senders=4"
        )
        log_path = os.path.join(work, "postgres.log")
        subprocess.run(
            [pg_ctl, "-D", data_dir, "-w", "-l", log_path, "-o", options, "start"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        started = True
        socket_path = os.path.join(socket_dir, f".s.PGSQL.{port}")

        main, startup_frames = open_connection(socket_path)
        captures["authentication.ok"] = one_frame(startup_frames, b"R")
        statuses = all_frames(startup_frames, b"S")
        captures["parameter_status.server_version"] = next(
            body for body in statuses if body.startswith(b"server_version\0")
        )
        captures["backend_key_data.v3_0"] = one_frame(startup_frames, b"K")
        captures["ready_for_query.idle"] = one_frame(startup_frames, b"Z")

        modern, modern_frames = open_connection(socket_path, version=(3, 2))
        captures["backend_key_data.v3_2"] = one_frame(modern_frames, b"K")
        send_message(modern, b"X", b"")
        modern.close()

        simple_query(
            main,
            "SET password_encryption='md5'; CREATE USER md5_user PASSWORD 'secret';",
        )
        simple_query(
            main,
            "SET password_encryption='scram-sha-256'; "
            "CREATE USER scram_user PASSWORD 'secret';",
        )
        simple_query(
            main,
            "SET password_encryption='scram-sha-256'; "
            "CREATE USER clear_user PASSWORD 'secret';",
        )
        hba_path = os.path.join(data_dir, "pg_hba.conf")
        with open(hba_path) as file:
            existing = file.read()
        extra = (
            "local all clear_user password\n"
            "local all md5_user md5\n"
            "local all scram_user scram-sha-256\n"
        )
        with open(hba_path, "w") as file:
            file.write(extra + existing)
        simple_query(main, "SELECT pg_reload_conf();")

        for section, user in (
            ("authentication.cleartext", "clear_user"),
            ("authentication.md5", "md5_user"),
            ("authentication.sasl", "scram_user"),
        ):
            auth_sock, auth_frames = open_connection(
                socket_path,
                version=(3, 0),
                params={"user": user, "database": "postgres"},
                stop_after=b"R",
            )
            captures[section] = one_frame(auth_frames, b"R")
            auth_sock.close()

        negotiate_sock, negotiate_frames = open_connection(
            socket_path,
            version=(3, 2),
            params={"user": "postgres", "database": "postgres", "_pq_.foo": "bar"},
            stop_after=b"v",
        )
        captures["negotiate_protocol_version"] = one_frame(negotiate_frames, b"v")
        negotiate_sock.close()

        frames = simple_query(main, "SELECT 1;")
        captures["command_complete.select_one"] = one_frame(frames, b"C")

        frames = simple_query(main, "SELECT 'one'::text, NULL::text;")
        captures["data_row.one_null"] = one_frame(frames, b"D")

        frames = simple_query(main, "SELECT 'one'::text, NULL::text, 'z'::text;")
        captures["data_row.one_null_z"] = one_frame(frames, b"D")

        frames = simple_query(main, "SELECT 1::int4 AS id;")
        captures["row_description.id"] = one_frame(frames, b"T")

        frames = simple_query(main, ";")
        captures["empty_query_response"] = one_frame(frames, b"I")

        frames = simple_query(main, "SELECT 1 / 0;")
        captures["error_response.division_by_zero"] = one_frame(frames, b"E")

        frames = simple_query(main, "SELECT * FROM no_such_table;")
        captures["error_response.missing_table"] = one_frame(frames, b"E")

        frames = simple_query(main, "SELECT FROM;")
        captures["error_response.syntax_error"] = one_frame(frames, b"E")

        simple_query(main, "CREATE TEMP TABLE uq(id int primary key);")
        simple_query(main, "INSERT INTO uq VALUES (1);")
        frames = simple_query(main, "INSERT INTO uq VALUES (1);")
        captures["error_response.unique_violation"] = one_frame(frames, b"E")

        frames = simple_query(
            main,
            "DO $$ BEGIN RAISE NOTICE 'hello'; END $$;",
        )
        captures["notice_response"] = one_frame(frames, b"N")

        frames = simple_query(main, "COPY (SELECT 1, 2) TO STDOUT;")
        captures["copy_out_response.text"] = one_frame(frames, b"H")
        captures["copy_data.text"] = one_frame(frames, b"d")
        captures["copy_done"] = one_frame(frames, b"c")

        frames = simple_query(
            main,
            "COPY (SELECT 1, 2) TO STDOUT WITH (FORMAT binary);",
        )
        captures["copy_out_response.binary"] = one_frame(frames, b"H")

        simple_query(main, "CREATE TEMP TABLE copy_t(a int, b text);")
        send_message(main, b"Q", b"COPY copy_t FROM STDIN;\0")
        frames = []
        while True:
            tag, body = read_frame(main)
            frames.append((tag, body))
            if tag == b"G":
                break
        captures["copy_in_response"] = one_frame(frames, b"G")
        send_message(main, b"d", b"1\tx\n")
        send_message(main, b"c", b"")
        while True:
            tag, _ = read_frame(main)
            if tag == b"Z":
                break

        send_message(main, b"P", b"\0SELECT $1::int4, $2::text\0" + struct.pack("!H", 0))
        send_message(main, b"D", b"S\0")
        send_message(main, b"S", b"")
        frames = []
        while True:
            tag, body = read_frame(main)
            frames.append((tag, body))
            if tag == b"Z":
                break
        captures["parse_complete"] = one_frame(frames, b"1")
        captures["parameter_description.two_params"] = one_frame(frames, b"t")

        send_message(main, b"P", b"st\0SELECT generate_series(1,2)\0" + struct.pack("!H", 0))
        send_message(
            main,
            b"B",
            b"\0st\0" + struct.pack("!H", 0) + struct.pack("!H", 0) + struct.pack("!H", 0),
        )
        send_message(main, b"E", b"\0" + struct.pack("!I", 1))
        send_message(main, b"S", b"")
        frames = []
        while True:
            tag, body = read_frame(main)
            frames.append((tag, body))
            if tag == b"Z":
                break
        captures["bind_complete"] = one_frame(frames, b"2")
        captures["portal_suspended"] = one_frame(frames, b"s")

        send_message(main, b"C", b"Sst\0")
        send_message(main, b"S", b"")
        frames = []
        while True:
            tag, body = read_frame(main)
            frames.append((tag, body))
            if tag == b"Z":
                break
        captures["close_complete"] = one_frame(frames, b"3")

        send_message(
            main,
            b"P",
            b"\0CREATE TEMP TABLE nodata(a int)\0" + struct.pack("!H", 0),
        )
        send_message(main, b"D", b"S\0")
        send_message(main, b"S", b"")
        frames = []
        while True:
            tag, body = read_frame(main)
            frames.append((tag, body))
            if tag == b"Z":
                break
        captures["no_data"] = one_frame(frames, b"n")

        frames = simple_query(
            main,
            "SELECT oid FROM pg_proc WHERE proname='current_database' AND pronargs=0;",
        )
        oid_text = data_row_values(one_frame(frames, b"D"))[0]
        if oid_text is None:
            raise ValueError("current_database oid is null")
        function_oid = int(oid_text)
        send_message(main, b"F", struct.pack("!IHHH", function_oid, 0, 0, 0))
        frames = []
        while True:
            tag, body = read_frame(main)
            frames.append((tag, body))
            if tag == b"Z":
                break
        captures["function_call_response"] = one_frame(frames, b"V")

        simple_query(main, "LISTEN chan;")
        sender, _ = open_connection(socket_path)
        simple_query(sender, "NOTIFY chan, 'payload';")
        captures["notification_response"] = read_frame(main)[1]
        send_message(sender, b"X", b"")
        sender.close()

        replication, _ = open_connection(
            socket_path,
            version=(3, 0),
            params={"user": "postgres", "replication": "true"},
        )
        frames = simple_query(replication, "IDENTIFY_SYSTEM")
        xlogpos = data_row_values(one_frame(frames, b"D"))[2]
        if xlogpos is None:
            raise ValueError("IDENTIFY_SYSTEM xlogpos is null")
        send_message(replication, b"Q", b"START_REPLICATION " + xlogpos + b"\0")
        tag, body = read_frame(replication)
        if tag != b"W":
            raise ValueError(f"START_REPLICATION returned {tag!r}, body {body!r}")
        captures["copy_both_response"] = body
        replication.close()

        send_message(main, b"X", b"")
        main.close()

        sections = [
            "authentication.ok",
            "authentication.cleartext",
            "authentication.md5",
            "authentication.sasl",
            "backend_key_data.v3_0",
            "backend_key_data.v3_2",
            "negotiate_protocol_version",
            "parameter_status.server_version",
            "ready_for_query.idle",
            "parse_complete",
            "bind_complete",
            "close_complete",
            "no_data",
            "empty_query_response",
            "portal_suspended",
            "copy_done",
            "command_complete.select_one",
            "data_row.one_null",
            "data_row.one_null_z",
            "row_description.id",
            "parameter_description.two_params",
            "copy_out_response.text",
            "copy_out_response.binary",
            "copy_in_response",
            "copy_both_response",
            "copy_data.text",
            "function_call_response",
            "notification_response",
            "notice_response",
            "error_response.division_by_zero",
            "error_response.missing_table",
            "error_response.syntax_error",
            "error_response.unique_violation",
        ]
        missing = [section for section in sections if section not in captures]
        if missing:
            raise ValueError(f"missing captures: {missing}")

        lines = [COMMENT]
        for section in sections:
            hex_section(section, captures[section], lines)
        return "\n".join(lines).rstrip("\n") + "\n"
    finally:
        if started:
            subprocess.run(
                [pg_ctl, "-D", data_dir, "-m", "immediate", "stop"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        shutil.rmtree(work, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bindir",
        default=os.environ.get("PG_BINDIR")
        or (os.path.dirname(shutil.which("postgres")) if shutil.which("postgres") else ""),
        help="directory with initdb, pg_ctl, and postgres (default: PG_BINDIR or PATH)",
    )
    args = parser.parse_args()
    if not args.bindir:
        parser.error("pass --bindir or set PG_BINDIR, or put PostgreSQL binaries on PATH")
    sys.stdout.write(capture(args.bindir))


if __name__ == "__main__":
    main()

//! Backend message bodies captured from a local PostgreSQL server.
//!
//! `fixtures/backend.txtar` holds hex bodies without the tag and length. The
//! backend tests read it at compile time. The build adds `testingx` only to the
//! test module, so production builds do not analyze this file.

const testingx = @import("testingx");

pub const backend = testingx.fixtures(@embedFile("fixtures/backend.txtar"));

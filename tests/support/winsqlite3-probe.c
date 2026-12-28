/* Windows x64 CI only. Exercise the platform SQLite ABI used by
   libraries/sqlite/api.crk without linking a Crank program. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <winsqlite/winsqlite3.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* The wrapper passes this bit even with older SDK headers. This probe
   exercises ordinary files only, not the handling of reparse points. */
enum { NOFOLLOW_BIT = 0x01000000 };
static WCHAR filename[MAX_PATH];
static sqlite3 *db, *reader;
static int released, created;

static void discard(sqlite3 *connection) {
    if (connection) {
        sqlite3_stmt *stmt;
        while ((stmt = sqlite3_next_stmt(connection, NULL)) != NULL) {
            (void)sqlite3_finalize(stmt);
        }
        (void)sqlite3_close(connection);
    }
}

static void cleanup(void) {
    discard(reader);
    discard(db);
    if (created) (void)DeleteFileW(filename);
}

#define CHECK(test) do { if (!(test)) { \
    fprintf(stderr, "line %d: %s\n", __LINE__, #test); \
    if (db) fprintf(stderr, "SQLite writer: %s\n", sqlite3_errmsg(db)); \
    puts("status=fail"); \
    exit(EXIT_FAILURE); \
} } while (0)

static void close_db(sqlite3 **connection) {
    CHECK(sqlite3_next_stmt(*connection, NULL) == NULL);
    CHECK(sqlite3_close(*connection) == SQLITE_OK);
    *connection = NULL;
}

static sqlite3_stmt *prepare(sqlite3 *connection, const char *sql) {
    sqlite3_stmt *stmt = NULL;
    int result = sqlite3_prepare_v2(connection, sql, (int)strlen(sql), &stmt, NULL);
    if (result != SQLITE_OK) fprintf(stderr, "prepare %s: %s\n", sql, sqlite3_errmsg(connection));
    CHECK(result == SQLITE_OK && stmt && sqlite3_db_handle(stmt) == connection);
    return stmt;
}

static void execute(sqlite3 *connection, const char *sql, int expected) {
    sqlite3_stmt *stmt = prepare(connection, sql);
    int result = sqlite3_step(stmt);
    if (result != expected) fprintf(stderr, "%s returned %d, expected %d\n", sql, result, expected);
    CHECK(result == expected);
    CHECK(sqlite3_finalize(stmt) == (expected == SQLITE_DONE ? SQLITE_OK : expected));
}

static void number(sqlite3 *connection, const char *sql, sqlite3_int64 expected) {
    sqlite3_stmt *stmt = prepare(connection, sql);
    CHECK(sqlite3_step(stmt) == SQLITE_ROW);
    CHECK(sqlite3_column_count(stmt) == 1 && sqlite3_column_type(stmt, 0) == SQLITE_INTEGER);
    CHECK(sqlite3_column_int64(stmt, 0) == expected);
    CHECK(sqlite3_step(stmt) == SQLITE_DONE);
    CHECK(sqlite3_finalize(stmt) == SQLITE_OK);
}

static void release_blob(void *p) {
    ++released;
    sqlite3_free(p);
}

static int bind_blob(sqlite3_stmt *stmt, int index, const char *bytes, int size) {
    void *copy = sqlite3_malloc(size ? size : 1);
    CHECK(copy != NULL);
    memcpy(copy, bytes, (size_t)size);
    return sqlite3_bind_blob(stmt, index, copy, size, release_blob);
}

static void store(void) {
    execute(db, "BEGIN IMMEDIATE", SQLITE_DONE);
    execute(db, "CREATE TABLE entries (name BLOB NOT NULL, key BLOB NOT NULL, value BLOB NOT NULL,"
                " PRIMARY KEY(name,key)) STRICT, WITHOUT ROWID", SQLITE_DONE);
    sqlite3_stmt *put = prepare(db, "INSERT INTO entries VALUES (?1, ?2, ?3)"
                                  " ON CONFLICT(name,key) DO UPDATE SET value=excluded.value");
    for (int i = 0; i < 2; ++i) {
        CHECK(bind_blob(put, 1, "t", 1) == SQLITE_OK);
        CHECK(bind_blob(put, 2, "k", 1) == SQLITE_OK);
        CHECK(bind_blob(put, 3, "a\0\xff", i ? 3 : 0) == SQLITE_OK);
        CHECK(sqlite3_step(put) == SQLITE_DONE);
        CHECK(sqlite3_reset(put) == SQLITE_OK);
        CHECK(sqlite3_clear_bindings(put) == SQLITE_OK);
        CHECK(released == 3 * (i + 1));
        if (!i) number(db, "SELECT typeof(value)='blob' AND length(value)=0 FROM entries", 1);
    }
    CHECK(sqlite3_finalize(put) == SQLITE_OK);
    execute(db, "COMMIT", SQLITE_DONE);
    number(db, "SELECT integrity_check='ok' FROM pragma_integrity_check", 1);
    number(db, "SELECT count(*) FROM pragma_table_list('entries') WHERE schema='main'"
               " AND type='table' AND strict=1 AND wr=1 AND ncol=3", 1);
    number(db, "SELECT count(*) FROM pragma_table_xinfo('entries','main') WHERE type='BLOB'"
               " AND [notnull]=1 AND hidden=0 AND (cid,name,pk)"
               " IN ((0,'name',1),(1,'key',2),(2,'value',0))", 3);
    sqlite3_stmt *row = prepare(db, "SELECT value FROM entries WHERE name=x'74' ORDER BY key");
    CHECK(sqlite3_step(row) == SQLITE_ROW);
    CHECK(sqlite3_column_type(row, 0) == SQLITE_BLOB);
    const void *value = sqlite3_column_blob(row, 0);
    CHECK(value && sqlite3_column_bytes(row, 0) == 3 && memcmp(value, "a\0\xff", 3) == 0);
    CHECK(sqlite3_step(row) == SQLITE_DONE);
    CHECK(sqlite3_finalize(row) == SQLITE_OK);
    puts("store=pass");
}

static void errors(const char *path) {
    sqlite3_stmt *stmt = NULL;
    CHECK(sqlite3_prepare_v2(db, "SELECT * FROM missing", -1, &stmt, NULL) == SQLITE_ERROR);
    CHECK(!stmt && sqlite3_errcode(db) == SQLITE_ERROR);
    stmt = prepare(db, "SELECT ?1");
    int before = released;
    CHECK(bind_blob(stmt, 1, "ok", 2) == SQLITE_OK);
    CHECK(bind_blob(stmt, 2, "bad", 3) == SQLITE_RANGE);
    CHECK(released == before + 1);
    CHECK(sqlite3_finalize(stmt) == SQLITE_OK && released == before + 2);

    /* Mirror sqlite.api.reset. A failed reset still needs a clear before reuse. */
    execute(db, "CREATE TEMP TABLE copies(value BLOB UNIQUE)", SQLITE_DONE);
    execute(db, "INSERT INTO copies VALUES(x'61')", SQLITE_DONE);
    stmt = prepare(db, "INSERT INTO copies VALUES(?1)");
    before = released;
    CHECK(bind_blob(stmt, 1, "b", 1) == SQLITE_OK);
    CHECK(bind_blob(stmt, 1, "a", 1) == SQLITE_OK && released == before + 1);
    CHECK(sqlite3_step(stmt) == SQLITE_CONSTRAINT);
    CHECK(sqlite3_reset(stmt) == SQLITE_CONSTRAINT && released == before + 1);
    CHECK(sqlite3_clear_bindings(stmt) == SQLITE_OK && released == before + 2);
    CHECK(sqlite3_step(stmt) == SQLITE_DONE);
    CHECK(sqlite3_reset(stmt) == SQLITE_OK);
    CHECK(bind_blob(stmt, 1, "", 0) == SQLITE_OK);
    CHECK(sqlite3_step(stmt) == SQLITE_DONE);
    CHECK(sqlite3_finalize(stmt) == SQLITE_OK && released == before + 3);
    number(db, "SELECT count(*) FROM copies WHERE value IS NULL", 1);
    number(db, "SELECT count(*) FROM copies WHERE value=x''", 1);

    CHECK(sqlite3_open_v2(path, &reader, SQLITE_OPEN_READONLY | NOFOLLOW_BIT, NULL) == SQLITE_OK);
    execute(reader, "DELETE FROM entries", SQLITE_READONLY);
    execute(reader, "BEGIN", SQLITE_DONE);
    number(reader, "SELECT count(*) FROM entries", 1);
    execute(db, "BEGIN IMMEDIATE", SQLITE_DONE);
    CHECK(!sqlite3_get_autocommit(db));
    execute(db, "INSERT INTO entries SELECT * FROM entries", SQLITE_CONSTRAINT);
    execute(db, "DELETE FROM entries", SQLITE_DONE);
    execute(db, "COMMIT", SQLITE_BUSY);
    CHECK(!sqlite3_get_autocommit(db));
    execute(db, "ROLLBACK", SQLITE_DONE);
    CHECK(sqlite3_get_autocommit(db));
    execute(reader, "COMMIT", SQLITE_DONE);
    close_db(&reader);
    number(db, "SELECT count(*) FROM entries", 1);
    puts("errors=pass");
}

static void doc_index(void) {
    execute(db, "BEGIN IMMEDIATE", SQLITE_DONE);
    execute(db, "CREATE TABLE pages (path BLOB PRIMARY KEY, source BLOB NOT NULL,"
                " metadata BLOB NOT NULL) WITHOUT ROWID", SQLITE_DONE);
    execute(db, "PRAGMA application_id = 1146045267", SQLITE_DONE);
    execute(db, "PRAGMA user_version = 1", SQLITE_DONE);
    number(db, "SELECT application_id=1146045267 AND user_version=1"
               " FROM pragma_application_id() CROSS JOIN pragma_user_version()", 1);
    execute(db, "INSERT INTO pages VALUES (x'61',x'62',x'63'),(x'64',x'65',x'66')", SQLITE_DONE);
    execute(db, "CREATE TEMP TABLE seen (path BLOB PRIMARY KEY) WITHOUT ROWID", SQLITE_DONE);
    number(db, "INSERT INTO temp.seen VALUES (x'61')"
               " RETURNING EXISTS (SELECT 1 FROM pages WHERE path=x'61' AND source=x'62')", 1);
    execute(db, "DELETE FROM pages WHERE path NOT IN (SELECT path FROM temp.seen)", SQLITE_DONE);
    execute(db, "COMMIT", SQLITE_DONE);
    number(db, "SELECT count(*) FROM pages WHERE metadata=x'63'", 1);
    number(db, "SELECT count(*) FROM pages", 1);
    puts("index=pass");
}

int main(void) {
    CHECK(atexit(cleanup) == 0);
    WCHAR dll[MAX_PATH], dir[MAX_PATH];
    char path[4 * MAX_PATH];
    HMODULE module = GetModuleHandleW(L"winsqlite3.dll");
    CHECK(module != NULL);
    DWORD length = GetModuleFileNameW(module, dll, MAX_PATH);
    CHECK(length && length < MAX_PATH);
    CHECK(WideCharToMultiByte(CP_UTF8, 0, dll, -1, path, (int)sizeof path, NULL, NULL));
    printf("dll_path=%s\nversion=%s\nsdk_version=%s\n", path, sqlite3_libversion(), SQLITE_VERSION);
#ifdef SQLITE_OPEN_NOFOLLOW
    puts("sdk_nofollow=1");
    CHECK(SQLITE_OPEN_NOFOLLOW == NOFOLLOW_BIT);
#else
    puts("sdk_nofollow=0");
#endif
    /* STRICT tables and pragma_table_list both require SQLite 3.37. */
    CHECK(sqlite3_libversion_number() >= 3037000);
    length = GetTempPathW(MAX_PATH, dir);
    CHECK(length && length < MAX_PATH);
    CHECK(GetTempFileNameW(dir, L"crk", 0, filename));
    created = 1;
    CHECK(WideCharToMultiByte(CP_UTF8, 0, filename, -1, path, (int)sizeof path, NULL, NULL));
    CHECK(sqlite3_open_v2(path, &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | NOFOLLOW_BIT, NULL) == SQLITE_OK);
    int current, peak;
    CHECK(sqlite3_status(SQLITE_STATUS_MALLOC_COUNT, &current, &peak, 0) == SQLITE_OK);
    printf("sqlite_allocations=%d\n", current);
    store();
    errors(path);
    close_db(&db);
    CHECK(DeleteFileW(filename));
    created = 0;
    CHECK(sqlite3_open_v2(path, &reader, SQLITE_OPEN_READONLY | NOFOLLOW_BIT, NULL) == SQLITE_CANTOPEN);
    if (reader) close_db(&reader);
    CHECK(sqlite3_open_v2(":memory:", &db, SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | NOFOLLOW_BIT, NULL) == SQLITE_OK);
    doc_index();
    close_db(&db);
    puts("status=pass");
    return EXIT_SUCCESS;
}

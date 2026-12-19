/* Avoid collisions with a host CRT that already declared these symbols. */
#define _invalid_parameter_handler mock_handler
#define _set_thread_local_invalid_parameter_handler mock_set_handler
#define _get_osfhandle mock_os_handle

typedef void (*mock_handler)(const wchar_t *, const wchar_t *, const wchar_t *, unsigned, uintptr_t);
static mock_handler current;
static mock_handler mock_set_handler(mock_handler next) {
    mock_handler previous = current;
    current = next;
    return previous;
}

static intptr_t mock_os_handle(int fd) {
    assert(fd >= 0);
    if (fd == 6) {
        assert(current);
        current(NULL, NULL, NULL, 0, 0);
        return -1;
    }
    if (fd == 7) return -2;
    return fd + 100; /* A handle is distinct from its CRT descriptor. */
}

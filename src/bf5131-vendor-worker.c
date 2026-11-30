// SPDX-License-Identifier: LGPL-2.1-or-later
// Standalone Windows ABI worker, built with an import library for kernel32.
typedef void *Handle;
typedef unsigned long Dword;

__declspec(dllimport) Handle GetStdHandle(Dword id);
__declspec(dllimport) Handle LoadLibraryA(const char *path);
__declspec(dllimport) void *GetProcAddress(Handle module, const char *name);
__declspec(dllimport) int ReadFile(Handle file, void *buffer, Dword size, Dword *count, void *overlapped);
__declspec(dllimport) int WriteFile(Handle file, const void *buffer, Dword size, Dword *count, void *overlapped);
__declspec(dllimport) void ExitProcess(unsigned code);

enum {
    FRAME_SIZE = 6912,
    BACKGROUND_OFFSET = FRAME_SIZE + 4,
    TEMPLATE_SIZE = 640000,
    ENGINE_ENROLL_RVA = 0x3020,
    ENGINE_MATCH_RVA = 0x3190,
};

typedef int (*Enroll)(const unsigned char *, int, int, unsigned char *, unsigned *, unsigned);
typedef int (*Match)(const unsigned char *, int, int, const unsigned char *, unsigned *);
typedef int (*QueryInterface)(void **);

static unsigned char samples[BACKGROUND_OFFSET + FRAME_SIZE];
static unsigned char enrolled[TEMPLATE_SIZE];

static int read_all(Handle input, unsigned char *data, Dword size)
{
    while (size) {
        Dword count;
        if (!ReadFile(input, data, size, &count, 0) || !count)
            return 0;
        data += count;
        size -= count;
    }
    return 1;
}

static int write_result(Handle output, int code, unsigned detail)
{
    struct { int code; unsigned detail; } response = { code, detail };
    Dword count;
    return WriteFile(output, &response, sizeof(response), &count, 0) && count == sizeof(response);
}

static int write_all(Handle output, const unsigned char *data, Dword size)
{
    while (size) {
        Dword count;
        if (!WriteFile(output, data, size, &count, 0) || !count)
            return 0;
        data += count;
        size -= count;
    }
    return 1;
}

void start(void)
{
    Handle output = GetStdHandle((Dword)-11);
    Handle input = GetStdHandle((Dword)-10);
    unsigned char *engine = LoadLibraryA("SYNOEngineAdapter.dll");
    if (!engine) {
        write_result(output, -1, 0);
        ExitProcess(1);
    }

    QueryInterface query = (QueryInterface)GetProcAddress(engine, "WbioQueryEngineInterface");
    void *interface = 0;
    if (!query || query(&interface) != 0 || !interface) {
        write_result(output, -2, 0);
        ExitProcess(1);
    }
    if (!write_result(output, 0, 1))
        ExitProcess(1);

    // These offsets apply only to the pinned, hash-checked 1.0.0.6 engine.
    Enroll enroll = (Enroll)(engine + ENGINE_ENROLL_RVA);
    Match match = (Match)(engine + ENGINE_MATCH_RVA);
    unsigned accepted = 0;
    unsigned char command;
    while (read_all(input, &command, 1)) {
        if (command == 'D') {
            if (!accepted || !write_result(output, 0, TEMPLATE_SIZE) ||
                !write_all(output, enrolled, sizeof(enrolled)))
                ExitProcess(2);
            continue;
        }
        if (command == 'L') {
            if (!read_all(input, enrolled, sizeof(enrolled)))
                ExitProcess(2);
            accepted = 1;
            if (!write_result(output, 0, TEMPLATE_SIZE))
                ExitProcess(1);
            continue;
        }
        if (command != 'E' && command != 'V')
            break;
        if (!read_all(input, samples, sizeof(samples)))
            ExitProcess(2);

        unsigned size = TEMPLATE_SIZE;
        int result;
        if (command == 'E') {
            result = enroll(samples, 64, 72, enrolled, &size, accepted);
            if (result == 0 && size == TEMPLATE_SIZE)
                accepted++;
        } else {
            result = accepted ? match(samples, 64, 72, enrolled, &size) : -3;
        }

        if (!write_result(output, result, accepted))
            ExitProcess(1);
    }
    ExitProcess(0);
}

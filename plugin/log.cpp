#include "log.h"

#include <windows.h>

#include <cstdarg>
#include <cstdio>
#include <mutex>
#include <string>

namespace nq {

namespace {

const long MAX_LOG_BYTES = 2 * 1024 * 1024;

std::mutex g_lock;
std::string g_path;

// Resolves the log path once. When the file has grown past the limit it is
// kept as plugin.log.old and a new one is started.
const std::string& logPath() {
    if (!g_path.empty()) return g_path;
    char base[MAX_PATH];
    const DWORD n = GetEnvironmentVariableA("LOCALAPPDATA", base, MAX_PATH);
    const std::string dir = std::string(n > 0 && n < MAX_PATH ? base : ".") + "\\NqTickerPlugin";
    CreateDirectoryA(dir.c_str(), nullptr);
    g_path = dir + "\\plugin.log";

    WIN32_FILE_ATTRIBUTE_DATA info;
    if (GetFileAttributesExA(g_path.c_str(), GetFileExInfoStandard, &info) &&
        (info.nFileSizeHigh > 0 || info.nFileSizeLow > static_cast<DWORD>(MAX_LOG_BYTES))) {
        MoveFileExA(g_path.c_str(), (g_path + ".old").c_str(), MOVEFILE_REPLACE_EXISTING);
    }
    return g_path;
}

}  // namespace

void log(const char* format, ...) {
    std::lock_guard<std::mutex> guard(g_lock);
    FILE* f = nullptr;
    if (fopen_s(&f, logPath().c_str(), "a") != 0 || f == nullptr) return;

    SYSTEMTIME t;
    GetLocalTime(&t);
    std::fprintf(f, "%04d-%02d-%02d %02d:%02d:%02d.%03d ", t.wYear, t.wMonth, t.wDay, t.wHour,
                 t.wMinute, t.wSecond, t.wMilliseconds);
    va_list args;
    va_start(args, format);
    std::vfprintf(f, format, args);
    va_end(args);
    std::fputc('\n', f);
    std::fclose(f);
}

}  // namespace nq

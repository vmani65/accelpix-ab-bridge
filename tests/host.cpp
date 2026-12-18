// Stand-in for AmiBroker: loads the plugin DLL and drives it the way
// AmiBroker does, so the whole plugin can be exercised without AmiBroker.
//
//   host.exe <dll> <seconds> [dbLastMs]
//
// dbLastMs is the time (epoch ms) of the single bar the pretend database
// already holds; omit it or pass 0 for an empty database. Prints the status
// light and every change to the newest bar, then all bars at the end.

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <vector>

#include "../plugin/ami.h"

typedef int (*GetPluginInfoFn)(PluginInfo*);
typedef int (*VoidFn)(void);
typedef int (*NotifyFn)(PluginNotification*);
typedef int (*GetQuotesExFn)(LPCTSTR, int, int, int, Quotation*, GQEContext*);
typedef int (*GetStatusFn)(PluginStatus*);

static int g_updates = 0;

static LRESULT CALLBACK wndProc(HWND w, UINT msg, WPARAM wp, LPARAM lp) {
    if (msg == WM_USER_STREAMING_UPDATE) {
        ++g_updates;
        return 0;
    }
    return DefWindowProcA(w, msg, wp, lp);
}

static void printBar(const char* label, const Quotation& q) {
    const PackedDate& d = q.DateTime.PackDate;
    std::printf("%s %04u-%02u-%02u %02u:%02u  O=%.2f H=%.2f L=%.2f C=%.2f V=%.0f OI=%.0f\n", label,
                (unsigned)d.Year, (unsigned)d.Month, (unsigned)d.Day, (unsigned)d.Hour, (unsigned)d.Minute, q.Open,
                q.High, q.Low, q.Price, q.Volume, q.OpenInterest);
}

int main(int argc, char** argv) {
    if (argc < 3) {
        std::printf("usage: host.exe <dll> <seconds> [dbLastMs]\n");
        return 2;
    }
    const int seconds = std::atoi(argv[2]);
    const long long dbLastMs = argc > 3 ? std::atoll(argv[3]) : 0;

    HMODULE dll = LoadLibraryA(argv[1]);
    if (dll == nullptr) {
        std::printf("cannot load %s (error %lu)\n", argv[1], GetLastError());
        return 1;
    }
    const auto getPluginInfo = (GetPluginInfoFn)GetProcAddress(dll, "GetPluginInfo");
    const auto init = (VoidFn)GetProcAddress(dll, "Init");
    const auto release = (VoidFn)GetProcAddress(dll, "Release");
    const auto notify = (NotifyFn)GetProcAddress(dll, "Notify");
    const auto getQuotesEx = (GetQuotesExFn)GetProcAddress(dll, "GetQuotesEx");
    const auto getStatus = (GetStatusFn)GetProcAddress(dll, "GetStatus");
    if (!getPluginInfo || !init || !release || !notify || !getQuotesEx || !getStatus ||
        !GetProcAddress(dll, "GetQuotes")) {
        std::printf("a required export is missing\n");
        return 1;
    }

    PluginInfo info{};
    getPluginInfo(&info);
    std::printf("plugin: %s / %s, type %d, version %d\n", info.szName, info.szVendor, info.nType, info.nVersion);

    WNDCLASSA wc{};
    wc.lpfnWndProc = wndProc;
    wc.lpszClassName = "NqTickerTestHost";
    RegisterClassA(&wc);
    HWND window = CreateWindowA(wc.lpszClassName, "", 0, 0, 0, 0, 0, HWND_MESSAGE, nullptr, nullptr, nullptr);

    init();
    PluginNotification pn{};
    pn.nStructSize = sizeof(pn);
    pn.nReason = REASON_DATABASE_LOADED;
    pn.hMainWnd = window;
    notify(&pn);

    const int size = 1000;
    std::vector<Quotation> quotes(size);
    int count = 0;
    if (dbLastMs > 0) {
        // The same packing the plugin uses, done by hand: IST calendar fields.
        const long long local = dbLastMs + 330LL * 60000;
        SYSTEMTIME st;
        FILETIME ft;
        const unsigned long long ticks = (unsigned long long)(local + 11644473600000LL) * 10000;
        ft.dwLowDateTime = (DWORD)ticks;
        ft.dwHighDateTime = (DWORD)(ticks >> 32);
        FileTimeToSystemTime(&ft, &st);
        Quotation q{};
        q.DateTime.PackDate.Year = st.wYear;
        q.DateTime.PackDate.Month = st.wMonth;
        q.DateTime.PackDate.Day = st.wDay;
        q.DateTime.PackDate.Hour = st.wHour;
        q.DateTime.PackDate.Minute = st.wMinute;
        q.Price = q.Open = q.High = q.Low = 1.0f;
        quotes[0] = q;
        count = 1;
        printBar("database holds", q);
    }

    char lastStatus[32] = "";
    Quotation lastShown{};
    int lastCount = count;
    const ULONGLONG end = GetTickCount64() + (ULONGLONG)seconds * 1000;
    while (GetTickCount64() < end) {
        MSG msg;
        while (PeekMessageA(&msg, nullptr, 0, 0, PM_REMOVE)) DispatchMessageA(&msg);

        PluginStatus status{};
        status.nStructSize = sizeof(status);
        getStatus(&status);
        if (std::strcmp(status.szShortMessage, lastStatus) != 0) {
            std::printf("status: %s\n", status.szShortMessage);
            strcpy_s(lastStatus, status.szShortMessage);
        }

        count = getQuotesEx("NIFTY-I", PERIODICITY_1MIN, count - 1, size, quotes.data(), nullptr);
        if (count > 0 && (count != lastCount || std::memcmp(&quotes[count - 1], &lastShown, sizeof(Quotation)) != 0)) {
            if (count != lastCount) std::printf("bars: %d\n", count);
            lastShown = quotes[count - 1];
            lastCount = count;
            printBar("  newest", lastShown);
        }
        Sleep(200);
    }

    pn.nReason = REASON_DATABASE_UNLOADED;
    notify(&pn);
    release();

    std::printf("--- %d bars, %d update messages\n", count, g_updates);
    for (int i = 0; i < count; ++i) printBar("", quotes[i]);
    FreeLibrary(dll);
    return 0;
}

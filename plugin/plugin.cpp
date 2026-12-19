// nqTicker data plug-in for AmiBroker.
//
// AmiBroker loads this DLL at startup. When a database that uses it as data
// source is opened, the plugin connects to nqTicker's AmiBroker feed on
// localhost, builds 1-minute bars from the ticks and hands them to AmiBroker,
// which stores them in the database (local data storage must be enabled).
//
// Continuity: before any bar is written for a symbol, the plugin asks
// nqTicker to replay everything since the last bar the database already has.
// Nothing is merged until that replay has arrived, so a gap is never sealed
// behind newer bars.

#include <atomic>
#include <cstring>
#include <mutex>
#include <string>
#include <vector>

#include "ami.h"
#include "bars.h"
#include "feed_client.h"
#include "log.h"
#include "protocol.h"
#include "quotes.h"

#define PLUGIN_NAME "nqTicker data plug-in"
#define VENDOR_NAME "novaquant"
#define PLUGIN_VERSION 10000
#define PLUGIN_ID PIDCODE('N', 'Q', 'T', 'K')
#define MIN_AMIBROKER_VERSION 530000

namespace {

const char* CONFIG_FILE = "NqTicker.ini";       // optional, next to the DLL
const char* DEFAULT_HOST = "127.0.0.1";
const int DEFAULT_PORT = 9193;
const ULONGLONG TICKS_FLOWING_MS = 15000;

struct Symbol {
    std::string ticker;         // AmiBroker's name, e.g. NIFTY_I
    std::string feedSymbol;     // nqTicker's name, e.g. NIFTY-1
    nq::BarSeries series;
    int64_t dbLast = 0;         // last bar the database held when first asked; 0 = not asked yet
    int64_t sentSince = 0;      // earliest replay requested on this connection; 0 = none
    int64_t replayedSince = 0;  // earliest replay received in full; 0 = none
    int replayBars = 0;         // bars received in the replay in progress
    bool unread = false;        // has bars AmiBroker has not collected yet
};

std::mutex g_lock;                      // guards g_symbols
std::vector<Symbol> g_symbols;
nq::FeedClient g_client;
std::atomic<HWND> g_window{nullptr};    // AmiBroker's main window
std::atomic<ULONGLONG> g_lastTick{0};   // GetTickCount64 of the last tick that changed a bar
std::atomic<bool> g_started{false};     // AmiBroker has finished starting up (it asked for the status)
bool g_running = false;
std::string g_host;
int g_port = 0;

int64_t nowMs() {
    FILETIME ft;
    GetSystemTimeAsFileTime(&ft);
    const uint64_t ticks = (static_cast<uint64_t>(ft.dwHighDateTime) << 32) | ft.dwLowDateTime;
    return static_cast<int64_t>(ticks / 10000 - 11644473600000ULL);
}

std::string configPath() {
    char path[MAX_PATH] = "";
    HMODULE self = nullptr;
    GetModuleHandleExA(GET_MODULE_HANDLE_EX_FLAG_FROM_ADDRESS | GET_MODULE_HANDLE_EX_FLAG_UNCHANGED_REFCOUNT,
                       reinterpret_cast<LPCSTR>(&configPath), &self);
    GetModuleFileNameA(self, path, MAX_PATH);
    std::string dir(path);
    dir.erase(dir.find_last_of("\\/") + 1);
    return dir + CONFIG_FILE;
}

// Reads NqTicker.ini. Every setting has a default, so the file is optional:
//   [feed]     host=127.0.0.1  port=9193
//   [symbols]  <AmiBroker ticker>=<nqTicker symbol>
void loadConfig() {
    const std::string path = configPath();
    char value[256];
    GetPrivateProfileStringA("feed", "host", DEFAULT_HOST, value, sizeof(value), path.c_str());
    g_host = value;
    g_port = static_cast<int>(GetPrivateProfileIntA("feed", "port", DEFAULT_PORT, path.c_str()));

    g_symbols.clear();
    char section[4096];
    GetPrivateProfileSectionA("symbols", section, sizeof(section), path.c_str());
    for (const char* entry = section; *entry; entry += std::strlen(entry) + 1) {
        const std::string pair(entry);
        const size_t eq = pair.find('=');
        if (eq == std::string::npos || eq == 0 || eq + 1 == pair.size()) continue;
        Symbol s;
        s.ticker = pair.substr(0, eq);
        s.feedSymbol = pair.substr(eq + 1);
        g_symbols.push_back(s);
    }
    if (g_symbols.empty()) {
        Symbol s;
        s.ticker = "NIFTY_I";
        s.feedSymbol = "NIFTY-1";
        g_symbols.push_back(s);
    }
}

// Asks nqTicker for the bars this symbol is missing, unless a request that
// already covers them was sent on this connection. Caller holds g_lock.
void requestReplay(Symbol& s) {
    int64_t since;
    if (s.dbLast == 0) {
        since = nq::istDayStart(nowMs());   // database not consulted yet
    } else if (s.replayedSince != 0 && s.replayedSince <= s.dbLast && !s.series.bars().empty()) {
        since = s.series.bars().back().start;   // reconnect: only what was missed
    } else {
        since = s.dbLast;
    }
    if (s.sentSince != 0 && s.sentSince <= since) return;
    g_client.send(nq::sinceRequest(s.feedSymbol, since));
    s.sentSince = since;
    s.replayBars = 0;
}

void onFeedState(bool connected) {
    std::lock_guard<std::mutex> guard(g_lock);
    for (Symbol& s : g_symbols) {
        s.sentSince = 0;
        if (connected) requestReplay(s);
    }
}

void onFeedLine(const std::string& line) {
    const nq::Message m = nq::parseLine(line);
    if (m.type == nq::Message::Invalid) return;

    bool refresh = false;
    if (m.type == nq::Message::Heartbeat) {
        // AmiBroker does not act on every refresh request. Whatever it has not
        // collected yet is offered again with each heartbeat, so the last tick
        // before a quiet spell is never left behind.
        std::lock_guard<std::mutex> guard(g_lock);
        for (const Symbol& s : g_symbols) refresh |= s.unread;
    } else {
        std::lock_guard<std::mutex> guard(g_lock);
        Symbol* s = nullptr;
        for (Symbol& candidate : g_symbols) {
            if (candidate.feedSymbol == m.symbol) s = &candidate;
        }
        if (s == nullptr) return;

        switch (m.type) {
        case nq::Message::Tick:
            if (s->series.onTick(m.ms, m.ltp, m.cumVolume, m.oi)) {
                g_lastTick = GetTickCount64();
                refresh = true;
            }
            break;
        case nq::Message::ReplayBar:
            if (s->series.onReplayBar(m.bar)) ++s->replayBars;
            break;
        case nq::Message::ReplayEnd:
            if (s->replayedSince == 0 || m.ms < s->replayedSince) s->replayedSince = m.ms;
            nq::log("%s: replay complete, %d bars.", s->ticker.c_str(), s->replayBars);
            s->replayBars = 0;
            refresh = true;
            break;
        default:
            break;
        }
        if (refresh) s->unread = true;
    }
    // A refresh request that reaches AmiBroker while it is still starting up
    // makes its "waiting for the data plugin" window more likely to stay on
    // screen. Bars that arrive that early stay marked unread and are offered
    // with the next heartbeat.
    const HWND window = g_window;
    if (refresh && g_started && window != nullptr) PostMessage(window, WM_USER_STREAMING_UPDATE, 0, 0);
}

void startFeed(HWND window) {
    if (g_running) return;
    {
        std::lock_guard<std::mutex> guard(g_lock);
        loadConfig();
    }
    g_window = window;
    g_started = false;
    g_lastTick = 0;
    g_running = true;
    nq::log("Starting: feed %s:%d, %d symbol(s).", g_host.c_str(), g_port,
            static_cast<int>(g_symbols.size()));
    g_client.start(g_host, g_port, onFeedLine, onFeedState);
}

void stopFeed() {
    if (!g_running) return;
    g_client.stop();   // joins the feed thread; g_lock must not be held here
    g_window = nullptr;
    std::lock_guard<std::mutex> guard(g_lock);
    g_symbols.clear();
    g_running = false;
    nq::log("Stopped.");
}

int fillStatus(PluginStatus* status) {
    g_started = true;
    const ULONGLONG last = g_lastTick;
    if (!g_client.connected()) {
        status->nStatusCode = 0x20000000;
        status->clrStatusColor = RGB(255, 0, 0);
        strcpy_s(status->szShortMessage, "DOWN");
        strcpy_s(status->szLongMessage,
                 "nqTicker feed is not reachable. Check that nqTicker is running; "
                 "the plug-in reconnects on its own.");
    } else if (last != 0 && GetTickCount64() - last < TICKS_FLOWING_MS) {
        status->nStatusCode = 0x00000000;
        status->clrStatusColor = RGB(0, 255, 0);
        strcpy_s(status->szShortMessage, "OK");
        strcpy_s(status->szLongMessage, "Connected to nqTicker; ticks are flowing.");
    } else {
        status->nStatusCode = 0x10000000;
        status->clrStatusColor = RGB(255, 255, 0);
        strcpy_s(status->szShortMessage, "IDLE");
        strcpy_s(status->szLongMessage,
                 "Connected to nqTicker, but no trades are arriving (market closed or feed idle).");
    }
    return 1;
}

}  // namespace

PLUGINAPI int GetPluginInfo(struct PluginInfo* pInfo) {
    static const PluginInfo info = {sizeof(PluginInfo), PLUGIN_TYPE_DATA, PLUGIN_VERSION, PLUGIN_ID,
                                    PLUGIN_NAME,        VENDOR_NAME,      0,              MIN_AMIBROKER_VERSION};
    *pInfo = info;
    return TRUE;
}

PLUGINAPI int Init(void) { return 1; }

PLUGINAPI int Release(void) {
    stopFeed();
    return 1;
}

PLUGINAPI int Notify(struct PluginNotification* pn) {
    if (pn == nullptr) return 0;
    if (pn->nReason & REASON_DATABASE_LOADED) startFeed(pn->hMainWnd);
    if (pn->nReason & REASON_DATABASE_UNLOADED) stopFeed();
    return 1;
}

// Called by AmiBroker whenever it needs a symbol's quotes. pQuotes holds the
// nLastValid + 1 bars the database already has, with room for nSize.
PLUGINAPI int GetQuotesEx(LPCTSTR pszTicker, int nPeriodicity, int nLastValid, int nSize,
                          struct Quotation* pQuotes, GQEContext*) {
    std::lock_guard<std::mutex> guard(g_lock);
    Symbol* s = nullptr;
    for (Symbol& candidate : g_symbols) {
        if (_stricmp(candidate.ticker.c_str(), pszTicker) == 0) s = &candidate;
    }
    // Only 1-minute databases are fed: the bars are built as 1-minute bars.
    if (s == nullptr || nPeriodicity != PERIODICITY_1MIN) return nLastValid + 1;

    if (s->dbLast == 0) {
        // 1 stands for "database is empty": replay as far back as nqTicker allows.
        s->dbLast = nLastValid >= 0 ? nq::fromAmiDate(pQuotes[nLastValid].DateTime.Date) : 1;
        if (g_client.connected()) requestReplay(*s);
    }
    const bool gapFilled = s->replayedSince != 0 && s->replayedSince <= s->dbLast;
    if (!gapFilled) return nLastValid + 1;

    s->unread = false;
    return nq::mergeBars(s->series.bars(), pQuotes, nLastValid, nSize);
}

// AmiBroker before 5.27 used this entry point; kept only because the plugin
// interface requires the export.
PLUGINAPI int GetQuotes(LPCTSTR, int, int nLastValid, int, struct QuotationFormat4*) {
    return nLastValid + 1;
}

PLUGINAPI int SetTimeBase(int nTimeBase) { return nTimeBase == PERIODICITY_1MIN ? 1 : 0; }

PLUGINAPI int Configure(LPCTSTR, struct InfoSite*) {
    const std::string text = std::string(PLUGIN_NAME) +
                             "\n\nThere is nothing to configure here. Optional settings are read from\n" +
                             configPath() + "\nwhen a database is loaded.";
    MessageBoxA(g_window, text.c_str(), PLUGIN_NAME, MB_OK | MB_ICONINFORMATION);
    return 1;
}

// The interface documentation names the status function both ways.
PLUGINAPI int GetStatus(struct PluginStatus* status) { return fillStatus(status); }
PLUGINAPI int GetPluginStatus(struct PluginStatus* status) { return fillStatus(status); }

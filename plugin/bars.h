// 1-minute bar building from nqTicker ticks. Pure logic: no Windows, no I/O.
//
// All times are epoch milliseconds (UTC). Exchange time is IST (UTC+05:30,
// no daylight saving), applied here as a fixed offset so the machine's own
// time zone never matters.
#pragma once

#include <cstdint>
#include <vector>

namespace nq {

const int64_t MINUTE_MS = 60 * 1000;
const int64_t DAY_MS = 24 * 60 * MINUTE_MS;
const int64_t IST_OFFSET_MS = 330 * MINUTE_MS;
// Bars are built only inside this window. Trading opens at 09:15; the end is
// deliberately later than the 15:30 close because closing-session trades keep
// arriving after it (TrueData history has bars up to 15:45). Inside the window
// a bar still needs real volume, so quiet minutes produce nothing.
const int SESSION_START_MIN = 9 * 60 + 15;   // 09:15 IST, first bar
const int SESSION_END_MIN = 16 * 60;         // 16:00 IST, exclusive

struct Civil {
    int year, month, day, hour, minute;
};

Civil toIst(int64_t epochMs);
int64_t fromIst(const Civil& c);
int64_t istDay(int64_t epochMs);          // days since epoch, IST calendar
int istMinuteOfDay(int64_t epochMs);
bool inSession(int64_t epochMs);
int64_t istDayStart(int64_t epochMs);     // 00:00 IST of that day, epoch ms

struct Bar {
    int64_t start = 0;       // bar start, minute aligned
    double open = 0, high = 0, low = 0, close = 0;
    double volume = 0;
    int64_t cumVolume = 0;   // day's cumulative volume at the bar's last tick
    double oi = 0;
};

// Bars of one symbol, ascending by start time.
//
// A tick carries the day's cumulative volume, so bar volume is the change in
// that number. A tick whose cumulative volume equals the previous tick's
// means nothing traded (market closed, holiday, feed idle) and is ignored,
// so stale quotes never create or alter a bar.
class BarSeries {
public:
    // Live tick. Returns true when a bar was created or changed.
    bool onTick(int64_t epochMs, double ltp, int64_t cumVolume, double oi);

    // Bar replayed from nqTicker's tick store. Fills gaps; when the minute
    // already exists from live ticks the two are combined.
    bool onReplayBar(const Bar& bar);

    const std::vector<Bar>& bars() const { return bars_; }
    void clear();

private:
    struct Tick {
        int64_t ms = 0;
        double ltp = 0;
        int64_t cum = 0;
        double oi = 0;
    };

    bool apply(const Tick& t, int64_t baseCum);

    std::vector<Bar> bars_;
    Tick last_;                 // most recent tick (or replayed bar end)
    bool haveLast_ = false;
    bool lastApplied_ = false;  // false: last_ is a first tick still held back
};

}  // namespace nq

#include "bars.h"

#include <algorithm>

namespace nq {

namespace {

const size_t MAX_BARS = 6000;     // about 16 sessions; AmiBroker keeps the rest
const size_t PRUNE_BARS = 1000;

// Calendar conversions after Howard Hinnant's public-domain algorithms.
int64_t daysFromCivil(int y, int m, int d) {
    y -= m <= 2;
    const int64_t era = (y >= 0 ? y : y - 399) / 400;
    const int64_t yoe = y - era * 400;
    const int64_t doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
    const int64_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    return era * 146097 + doe - 719468;
}

void civilFromDays(int64_t z, int& y, int& m, int& d) {
    z += 719468;
    const int64_t era = (z >= 0 ? z : z - 146096) / 146097;
    const int64_t doe = z - era * 146097;
    const int64_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    const int64_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    const int64_t mp = (5 * doy + 2) / 153;
    d = static_cast<int>(doy - (153 * mp + 2) / 5 + 1);
    m = static_cast<int>(mp + (mp < 10 ? 3 : -9));
    y = static_cast<int>(yoe + era * 400 + (m <= 2));
}

}  // namespace

Civil toIst(int64_t epochMs) {
    const int64_t local = epochMs + IST_OFFSET_MS;
    const int64_t days = local / DAY_MS;
    const int minuteOfDay = static_cast<int>((local % DAY_MS) / MINUTE_MS);
    Civil c{};
    civilFromDays(days, c.year, c.month, c.day);
    c.hour = minuteOfDay / 60;
    c.minute = minuteOfDay % 60;
    return c;
}

int64_t fromIst(const Civil& c) {
    return daysFromCivil(c.year, c.month, c.day) * DAY_MS +
           (c.hour * 60 + c.minute) * MINUTE_MS - IST_OFFSET_MS;
}

int64_t istDay(int64_t epochMs) { return (epochMs + IST_OFFSET_MS) / DAY_MS; }

int istMinuteOfDay(int64_t epochMs) {
    return static_cast<int>(((epochMs + IST_OFFSET_MS) % DAY_MS) / MINUTE_MS);
}

bool inSession(int64_t epochMs) {
    const int m = istMinuteOfDay(epochMs);
    return m >= SESSION_START_MIN && m < SESSION_END_MIN;
}

int64_t istDayStart(int64_t epochMs) {
    return istDay(epochMs) * DAY_MS - IST_OFFSET_MS;
}

void BarSeries::clear() {
    bars_.clear();
    haveLast_ = false;
    lastApplied_ = false;
}

bool BarSeries::onTick(int64_t epochMs, double ltp, int64_t cumVolume, double oi) {
    if (epochMs <= 0 || ltp <= 0 || cumVolume < 0) return false;
    const Tick t{epochMs, ltp, cumVolume, oi};

    if (!haveLast_ || istDay(t.ms) != istDay(last_.ms)) {
        // The first tick of a day cannot be told apart from a stale quote of
        // the previous session, so it is held back until the next tick shows
        // which it was.
        last_ = t;
        haveLast_ = true;
        lastApplied_ = false;
        return false;
    }
    if (t.cum == last_.cum) return false;   // nothing traded

    bool changed = false;
    if (t.cum < last_.cum) {
        if (t.ms <= last_.ms) return false;   // older tick delivered again
        // The day's count restarted, so last_ was a stale quote and this is
        // the first real tick of the session.
        changed = apply(t, 0);
    } else {
        if (!lastApplied_) {
            // Only the opening tick of the session is known to count the
            // day's volume from zero; elsewhere its share is unknown.
            const bool opening = istMinuteOfDay(last_.ms) == SESSION_START_MIN;
            changed |= apply(last_, opening ? 0 : last_.cum);
        }
        changed |= apply(t, last_.cum);
    }
    last_ = t;
    lastApplied_ = true;

    if (bars_.size() > MAX_BARS) bars_.erase(bars_.begin(), bars_.begin() + PRUNE_BARS);
    return changed;
}

bool BarSeries::apply(const Tick& t, int64_t baseCum) {
    if (!inSession(t.ms)) return false;
    const int64_t start = t.ms - t.ms % MINUTE_MS;
    if (!bars_.empty() && start < bars_.back().start) return false;   // late tick

    const double volume = static_cast<double>(std::max<int64_t>(0, t.cum - baseCum));
    if (bars_.empty() || start > bars_.back().start) {
        Bar b;
        b.start = start;
        b.open = b.high = b.low = b.close = t.ltp;
        b.volume = volume;
        b.cumVolume = t.cum;
        b.oi = t.oi;
        bars_.push_back(b);
    } else {
        Bar& b = bars_.back();
        b.high = std::max(b.high, t.ltp);
        b.low = std::min(b.low, t.ltp);
        b.close = t.ltp;
        b.volume += volume;
        b.cumVolume = t.cum;
        b.oi = t.oi;
    }
    return true;
}

bool BarSeries::onReplayBar(const Bar& bar) {
    if (bar.start <= 0 || bar.start % MINUTE_MS != 0 || !inSession(bar.start)) return false;
    if (bar.open <= 0 || bar.high < bar.low) return false;

    auto it = std::lower_bound(bars_.begin(), bars_.end(), bar.start,
                               [](const Bar& b, int64_t start) { return b.start < start; });
    if (it == bars_.end() || it->start != bar.start) {
        it = bars_.insert(it, bar);
    } else {
        // The minute was already built from live ticks, possibly only its
        // later part. The replay knows the earlier part; live knows the end.
        Bar& live = *it;
        const bool liveIsLater = live.cumVolume >= bar.cumVolume;
        live.open = bar.open;
        live.high = std::max(live.high, bar.high);
        live.low = std::min(live.low, bar.low);
        live.volume = bar.volume +
                      static_cast<double>(std::max<int64_t>(0, live.cumVolume - bar.cumVolume));
        if (!liveIsLater) {
            live.close = bar.close;
            live.cumVolume = bar.cumVolume;
            live.oi = bar.oi;
        }
    }

    // A replayed bar that is the newest data sets the volume baseline for the
    // live ticks that follow. It is stamped at the end of its minute so that
    // ticks the replay already counted (lower volume, earlier time) are
    // recognised as old, while later ticks of the same minute still apply.
    const int64_t barEnd = bar.start + MINUTE_MS - 1;
    if (it + 1 == bars_.end() && (!haveLast_ || barEnd >= last_.ms)) {
        last_ = Tick{barEnd, it->close, it->cumVolume, it->oi};
        haveLast_ = true;
        lastApplied_ = true;
    }
    return true;
}

}  // namespace nq

#include "quotes.h"

#include <algorithm>
#include <cstring>

namespace nq {

DATE_TIME_INT toAmiDate(int64_t epochMs) {
    const Civil c = toIst(epochMs);
    AmiDate d;
    d.Date = 0;
    d.PackDate.Year = c.year;
    d.PackDate.Month = c.month;
    d.PackDate.Day = c.day;
    d.PackDate.Hour = c.hour;
    d.PackDate.Minute = c.minute;
    return d.Date;
}

int64_t fromAmiDate(DATE_TIME_INT date) {
    AmiDate d;
    d.Date = date;
    Civil c{};
    c.year = d.PackDate.Year;
    c.month = d.PackDate.Month;
    c.day = d.PackDate.Day;
    // End-of-day quotes carry marker values instead of a time.
    const bool eod = d.PackDate.Hour == DATE_EOD_HOURS;
    c.hour = eod ? 23 : d.PackDate.Hour;
    c.minute = eod ? 59 : d.PackDate.Minute;
    return fromIst(c);
}

// Year down to minute live in the upper half of a date. The lower half holds
// seconds and flag bits, which other data sources set on their 1-minute bars,
// so two quotes are the same minute when their upper halves match.
static uint32_t minuteKey(DATE_TIME_INT date) { return static_cast<uint32_t>(date >> 32); }

static Quotation toQuotation(const Bar& b) {
    Quotation q;
    q.DateTime.Date = toAmiDate(b.start);
    q.Price = static_cast<float>(b.close);
    q.Open = static_cast<float>(b.open);
    q.High = static_cast<float>(b.high);
    q.Low = static_cast<float>(b.low);
    q.Volume = static_cast<float>(b.volume);
    q.OpenInterest = static_cast<float>(b.oi);
    q.AuxData1 = 0;
    q.AuxData2 = 0;
    return q;
}

int mergeBars(const std::vector<Bar>& bars, Quotation* quotes, int nLastValid, int nSize) {
    int count = nLastValid + 1;
    if (bars.empty() || nSize <= 0 || quotes == nullptr) return count;

    // Quotes before `keep` are older than every bar and stay as they are.
    const uint32_t first = minuteKey(toAmiDate(bars.front().start));
    const int keep = static_cast<int>(
        std::lower_bound(quotes, quotes + count, first,
                         [](const Quotation& q, uint32_t minute) { return minuteKey(q.DateTime.Date) < minute; }) -
        quotes);

    // Merge the remaining quotes with the bars; a bar wins over a quote of
    // the same minute.
    std::vector<Quotation> merged;
    merged.reserve((count - keep) + bars.size());
    int qi = keep;
    size_t bi = 0;
    while (qi < count || bi < bars.size()) {
        if (bi == bars.size()) {
            merged.push_back(quotes[qi++]);
            continue;
        }
        const uint32_t barMinute = minuteKey(toAmiDate(bars[bi].start));
        if (qi < count && minuteKey(quotes[qi].DateTime.Date) < barMinute) {
            merged.push_back(quotes[qi++]);
        } else {
            while (qi < count && minuteKey(quotes[qi].DateTime.Date) == barMinute) ++qi;
            merged.push_back(toQuotation(bars[bi++]));
        }
    }

    // Fit into nSize by dropping the oldest quotes.
    int kept = keep;
    size_t skip = 0;
    const long long excess = static_cast<long long>(kept) + static_cast<long long>(merged.size()) - nSize;
    if (excess > 0) {
        if (excess <= kept) {
            std::memmove(quotes, quotes + excess, static_cast<size_t>(kept - excess) * sizeof(Quotation));
            kept -= static_cast<int>(excess);
        } else {
            skip = static_cast<size_t>(excess - kept);
            kept = 0;
        }
    }
    const size_t n = merged.size() - skip;
    std::memcpy(quotes + kept, merged.data() + skip, n * sizeof(Quotation));
    return kept + static_cast<int>(n);
}

}  // namespace nq

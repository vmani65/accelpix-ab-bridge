// Tests for the plugin's pure logic: bar building, replay handling, merging
// into AmiBroker's quotation array, and the wire protocol. No AmiBroker, no
// network. Exit code 0 means every check passed.

#include <cmath>
#include <cstdio>
#include <vector>

#include "../plugin/bars.h"
#include "../plugin/protocol.h"
#include "../plugin/quotes.h"

static int g_failed = 0;
static int g_checks = 0;

#define CHECK(cond)                                                        \
    do {                                                                   \
        ++g_checks;                                                        \
        if (!(cond)) {                                                     \
            ++g_failed;                                                    \
            std::printf("FAILED %s:%d  %s\n", __FILE__, __LINE__, #cond);  \
        }                                                                  \
    } while (0)

static bool nearly(double a, double b) { return std::fabs(a - b) < 1e-6; }

// Epoch ms of an IST wall-clock time.
static int64_t ist(int y, int mo, int d, int h, int mi, int sec = 0, int ms = 0) {
    return nq::fromIst(nq::Civil{y, mo, d, h, mi}) + sec * 1000 + ms;
}

static void testTime() {
    // 2026-12-18 09:15 IST is 03:45 UTC.
    CHECK(ist(2026, 12, 18, 9, 15) == 1797565500000LL);
    const nq::Civil c = nq::toIst(1797565500000LL);
    CHECK(c.year == 2026 && c.month == 12 && c.day == 18 && c.hour == 9 && c.minute == 15);
    CHECK(nq::inSession(ist(2026, 12, 18, 9, 15)));
    CHECK(nq::inSession(ist(2026, 12, 18, 15, 45)));
    CHECK(nq::inSession(ist(2026, 12, 18, 15, 59, 59)));
    CHECK(!nq::inSession(ist(2026, 12, 18, 9, 14, 59)));
    CHECK(!nq::inSession(ist(2026, 12, 18, 16, 0)));
    CHECK(nq::istDayStart(ist(2026, 12, 18, 9, 15)) == ist(2026, 12, 18, 0, 0));
    // Leap day and year end survive the round trip.
    CHECK(nq::toIst(ist(2028, 2, 29, 10, 0)).day == 29);
    CHECK(nq::toIst(ist(2026, 12, 31, 23, 59)).month == 12);
}

static void testTicksBecomeBars() {
    nq::BarSeries s;
    // The opening tick is held until the next one proves the feed is live.
    CHECK(!s.onTick(ist(2026, 12, 18, 9, 15, 0, 100), 100.0, 500, 10));
    CHECK(s.bars().empty());
    CHECK(s.onTick(ist(2026, 12, 18, 9, 15, 0, 350), 101.0, 700, 11));
    CHECK(s.onTick(ist(2026, 12, 18, 9, 15, 30), 99.0, 900, 12));
    CHECK(s.onTick(ist(2026, 12, 18, 9, 16, 1), 102.0, 1000, 13));

    CHECK(s.bars().size() == 2);
    const nq::Bar& a = s.bars()[0];
    CHECK(a.start == ist(2026, 12, 18, 9, 15));
    CHECK(nearly(a.open, 100) && nearly(a.high, 101) && nearly(a.low, 99) && nearly(a.close, 99));
    CHECK(nearly(a.volume, 900));          // the opening tick counts from zero
    CHECK(nearly(a.oi, 12));
    const nq::Bar& b = s.bars()[1];
    CHECK(b.start == ist(2026, 12, 18, 9, 16));
    CHECK(nearly(b.open, 102) && nearly(b.volume, 100));
}

static void testIdleFeedIsIgnored() {
    nq::BarSeries s;
    // A holiday: the same quote over and over, inside session hours.
    for (int i = 0; i < 20; ++i) {
        CHECK(!s.onTick(ist(2026, 12, 25, 10, 0, i), 100.0, 5000000, 10));
    }
    CHECK(s.bars().empty());
}

static void testStaleQuoteBeforeOpen() {
    nq::BarSeries s;
    // Yesterday's last trade is still quoted before today's open.
    CHECK(!s.onTick(ist(2026, 12, 18, 9, 0), 250.0, 5000000, 10));
    CHECK(!s.onTick(ist(2026, 12, 18, 9, 14, 59), 250.0, 5000000, 10));
    CHECK(!s.onTick(ist(2026, 12, 18, 9, 15, 0, 100), 250.0, 5000000, 10));
    // First real trade: the day's count restarts.
    CHECK(s.onTick(ist(2026, 12, 18, 9, 15, 0, 350), 260.0, 800, 11));
    CHECK(s.bars().size() == 1);
    CHECK(nearly(s.bars()[0].open, 260) && nearly(s.bars()[0].volume, 800));
}

static void testOutsideSession() {
    nq::BarSeries s;
    s.onTick(ist(2026, 12, 18, 15, 59, 50), 100.0, 1000, 1);
    s.onTick(ist(2026, 12, 18, 15, 59, 55), 101.0, 1100, 1);
    CHECK(s.bars().size() == 1);
    // Volume reported after the window change no bar.
    CHECK(!s.onTick(ist(2026, 12, 18, 16, 0, 1), 102.0, 1200, 1));
    CHECK(s.bars().size() == 1 && nearly(s.bars()[0].close, 101));
}

static void testNextDay() {
    nq::BarSeries s;
    s.onTick(ist(2026, 12, 17, 15, 29, 0), 100.0, 4000000, 1);
    s.onTick(ist(2026, 12, 17, 15, 29, 30), 101.0, 4000100, 1);
    // Next morning, no quote at all before the open.
    CHECK(!s.onTick(ist(2026, 12, 18, 9, 15, 0, 100), 105.0, 600, 2));
    CHECK(s.onTick(ist(2026, 12, 18, 9, 15, 0, 350), 106.0, 900, 2));
    CHECK(s.bars().size() == 2);
    CHECK(nearly(s.bars()[1].open, 105) && nearly(s.bars()[1].volume, 900));
}

static nq::Bar bar(int64_t start, double o, double h, double l, double c, double v, int64_t cum) {
    nq::Bar b;
    b.start = start;
    b.open = o;
    b.high = h;
    b.low = l;
    b.close = c;
    b.volume = v;
    b.cumVolume = cum;
    b.oi = 7;
    return b;
}

static void testReplayThenLive() {
    nq::BarSeries s;
    CHECK(s.onReplayBar(bar(ist(2026, 12, 18, 10, 0), 100, 105, 99, 104, 300, 10300)));
    CHECK(s.onReplayBar(bar(ist(2026, 12, 18, 10, 1), 104, 106, 103, 105, 200, 10500)));   // current minute so far

    // A tick the replay already counted arrives again: ignored.
    CHECK(!s.onTick(ist(2026, 12, 18, 10, 1, 10), 103.5, 10450, 7));
    CHECK(!s.onTick(ist(2026, 12, 18, 10, 1, 12), 105.0, 10500, 7));
    // Later ticks of the same minute extend the replayed bar.
    CHECK(s.onTick(ist(2026, 12, 18, 10, 1, 20), 107.0, 10560, 8));
    CHECK(s.onTick(ist(2026, 12, 18, 10, 2, 0, 5), 106.0, 10600, 8));

    CHECK(s.bars().size() == 3);
    const nq::Bar& m1 = s.bars()[1];
    CHECK(nearly(m1.open, 104) && nearly(m1.high, 107) && nearly(m1.low, 103) && nearly(m1.close, 107));
    CHECK(nearly(m1.volume, 260));
    CHECK(nearly(s.bars()[2].volume, 40));
}

static void testReplayCompletesLiveBar() {
    nq::BarSeries s;
    // Live ticks only saw the second half of 10:00.
    s.onTick(ist(2026, 12, 18, 10, 0, 40), 104.0, 10250, 7);
    s.onTick(ist(2026, 12, 18, 10, 0, 50), 103.0, 10300, 7);
    s.onTick(ist(2026, 12, 18, 10, 1, 5), 103.5, 10350, 7);
    CHECK(s.bars().size() == 2);

    // The replay was taken at 10:00:45 and knows the first half.
    CHECK(s.onReplayBar(bar(ist(2026, 12, 18, 10, 0), 100, 105, 99, 104, 260, 10260)));
    CHECK(s.onReplayBar(bar(ist(2026, 12, 18, 9, 59), 98, 100, 97, 100, 150, 10000)));

    CHECK(s.bars().size() == 3);
    CHECK(s.bars()[0].start == ist(2026, 12, 18, 9, 59));
    const nq::Bar& m0 = s.bars()[1];
    CHECK(nearly(m0.open, 100) && nearly(m0.high, 105) && nearly(m0.low, 99) && nearly(m0.close, 103));
    CHECK(nearly(m0.volume, 300));         // 260 replayed + 40 traded after it
    // Live ticks carry on from the live baseline, not from the older replay.
    CHECK(s.onTick(ist(2026, 12, 18, 10, 1, 10), 104.0, 10400, 7));
    CHECK(nearly(s.bars()[2].volume, 100));
}

static void testReplayRejectsBadBars() {
    nq::BarSeries s;
    CHECK(!s.onReplayBar(bar(ist(2026, 12, 18, 8, 0), 100, 105, 99, 104, 1, 1)));        // outside session
    CHECK(!s.onReplayBar(bar(ist(2026, 12, 18, 10, 0) + 5, 100, 105, 99, 104, 1, 1)));   // not minute aligned
    CHECK(!s.onReplayBar(bar(ist(2026, 12, 18, 10, 0), 100, 99, 105, 104, 1, 1)));       // high below low
    CHECK(s.bars().empty());
}

static Quotation quote(int64_t start, float close) {
    Quotation q{};
    q.DateTime.Date = nq::toAmiDate(start);
    q.Price = q.Open = q.High = q.Low = close;
    return q;
}

static void testAmiDate() {
    const int64_t t = ist(2026, 12, 18, 14, 37);
    AmiDate d;
    d.Date = nq::toAmiDate(t);
    CHECK(d.PackDate.Year == 2026 && d.PackDate.Month == 12 && d.PackDate.Day == 18);
    CHECK(d.PackDate.Hour == 14 && d.PackDate.Minute == 37 && d.PackDate.Second == 0);
    CHECK(nq::fromAmiDate(d.Date) == t);
    CHECK(nq::toAmiDate(t) < nq::toAmiDate(t + nq::MINUTE_MS));
    CHECK(nq::toAmiDate(ist(2026, 12, 18, 15, 29)) < nq::toAmiDate(ist(2026, 12, 19, 9, 15)));
}

static void testMerge() {
    const int64_t t0 = ist(2026, 12, 18, 10, 0);
    std::vector<nq::Bar> bars;
    bars.push_back(bar(t0 + 1 * nq::MINUTE_MS, 11, 12, 10, 11.5, 50, 0));
    bars.push_back(bar(t0 + 2 * nq::MINUTE_MS, 12, 13, 11, 12.5, 60, 0));
    bars.push_back(bar(t0 + 3 * nq::MINUTE_MS, 13, 14, 12, 13.5, 70, 0));

    // Database holds 10:00 and an older version of 10:01; room for more.
    Quotation q[8] = {quote(t0, 1.0f), quote(t0 + nq::MINUTE_MS, 2.0f)};
    int n = nq::mergeBars(bars, q, 1, 8);
    CHECK(n == 4);
    CHECK(q[0].Price == 1.0f);                                   // untouched
    CHECK(q[1].Price == 11.5f && q[1].Volume == 50.0f);          // replaced
    CHECK(q[3].DateTime.Date == nq::toAmiDate(t0 + 3 * nq::MINUTE_MS) && q[3].OpenInterest == 7.0f);

    // Merging the same bars again changes nothing.
    CHECK(nq::mergeBars(bars, q, n - 1, 8) == 4);

    // Empty database.
    Quotation empty[8];
    CHECK(nq::mergeBars(bars, empty, -1, 8) == 3 && empty[0].Open == 11.0f);

    // No bars: the array is returned as it came.
    CHECK(nq::mergeBars(std::vector<nq::Bar>(), q, 3, 8) == 4);

    // Full array: the oldest quotes make room.
    Quotation full[3] = {quote(t0 - nq::MINUTE_MS, 0.5f), quote(t0, 1.0f), quote(t0 + nq::MINUTE_MS, 2.0f)};
    CHECK(nq::mergeBars(bars, full, 2, 3) == 3);
    CHECK(full[0].Price == 11.5f && full[2].Price == 13.5f);

    // More new bars than the array holds: the newest are kept.
    Quotation tiny[2] = {quote(t0, 1.0f)};
    CHECK(nq::mergeBars(bars, tiny, 0, 2) == 2);
    CHECK(tiny[0].Price == 12.5f && tiny[1].Price == 13.5f);

    // A gap in the bars leaves the database's quote in that gap alone.
    std::vector<nq::Bar> gappy;
    gappy.push_back(bars[0]);
    gappy.push_back(bars[2]);
    Quotation g[8] = {quote(t0 + 2 * nq::MINUTE_MS, 9.0f)};
    CHECK(nq::mergeBars(gappy, g, 0, 8) == 3 && g[1].Price == 9.0f);

    // TrueData's bars carry flag bits in the lower half of the date. Such a
    // quote is still the same minute: it is replaced, not kept next to the bar.
    Quotation other[8] = {quote(t0, 1.0f), quote(t0 + nq::MINUTE_MS, 2.0f)};
    other[0].DateTime.Date |= 0x2a;
    other[1].DateTime.Date |= 0x2a;
    CHECK(nq::mergeBars(bars, other, 1, 8) == 4);
    CHECK(other[0].Price == 1.0f && other[1].Price == 11.5f && other[2].Price == 12.5f);
}

static void testProtocol() {
    nq::Message m = nq::parseLine("T,NIFTY-1,1797565500123,25802.35,123456,9876543");
    CHECK(m.type == nq::Message::Tick && m.symbol == "NIFTY-1");
    CHECK(m.ms == 1797565500123LL && nearly(m.ltp, 25802.35) && m.cumVolume == 123456 && nearly(m.oi, 9876543));

    m = nq::parseLine("B,NIFTY-1,1797565500000,100,105,99,104,300,10300,7\r");
    CHECK(m.type == nq::Message::ReplayBar && m.bar.start == 1797565500000LL);
    CHECK(nearly(m.bar.high, 105) && nearly(m.bar.volume, 300) && m.bar.cumVolume == 10300);

    m = nq::parseLine("E,NIFTY-1,1797565500000");
    CHECK(m.type == nq::Message::ReplayEnd && m.ms == 1797565500000LL);
    CHECK(nq::parseLine("H").type == nq::Message::Heartbeat);

    CHECK(nq::parseLine("").type == nq::Message::Invalid);
    CHECK(nq::parseLine("T,NIFTY-1,abc,1,2,3").type == nq::Message::Invalid);
    CHECK(nq::parseLine("T,NIFTY-1,1,2,3").type == nq::Message::Invalid);
    CHECK(nq::parseLine("T,,1,2,3,4").type == nq::Message::Invalid);
    CHECK(nq::parseLine("X,NIFTY-1,1").type == nq::Message::Invalid);

    CHECK(nq::sinceRequest("NIFTY-1", 1797565500000LL) == "S,NIFTY-1,1797565500000\n");
}

int main() {
    testTime();
    testTicksBecomeBars();
    testIdleFeedIsIgnored();
    testStaleQuoteBeforeOpen();
    testOutsideSession();
    testNextDay();
    testReplayThenLive();
    testReplayCompletesLiveBar();
    testReplayRejectsBadBars();
    testAmiDate();
    testMerge();
    testProtocol();
    std::printf("%d checks, %d failed\n", g_checks, g_failed);
    return g_failed == 0 ? 0 : 1;
}

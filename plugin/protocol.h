// Wire protocol between the plugin (client) and nqTicker's AmiBroker feed
// consumer (server, 127.0.0.1). Text lines ending in '\n', comma separated.
// Times are epoch milliseconds (UTC). Symbols are nqTicker's (e.g. NIFTY-1).
//
// Plugin -> nqTicker
//   S,<symbol>,<sinceMs>     replay 1-minute bars starting at or after
//                            sinceMs, then stream live ticks for the symbol
//
// nqTicker -> plugin
//   B,<symbol>,<startMs>,<open>,<high>,<low>,<close>,<volume>,<cumVolume>,<oi>
//                            one replayed bar (the current minute included)
//   E,<symbol>,<sinceMs>     the replay requested with this sinceMs is complete
//   T,<symbol>,<ms>,<ltp>,<cumVolume>,<oi>
//                            live tick; cumVolume is the day's running total
//   H                        heartbeat, sent every few seconds
//
// nqTicker sends nothing but heartbeats for a symbol until its first S.
#pragma once

#include <cstdint>
#include <string>

#include "bars.h"

namespace nq {

struct Message {
    enum Type { Invalid, Tick, ReplayBar, ReplayEnd, Heartbeat };
    Type type = Invalid;
    std::string symbol;
    int64_t ms = 0;        // Tick: tick time. ReplayEnd: the echoed sinceMs
    double ltp = 0;        // Tick
    int64_t cumVolume = 0; // Tick
    double oi = 0;         // Tick
    Bar bar;               // ReplayBar
};

// Parses one line (without the trailing newline). Malformed lines give
// Message::Invalid.
Message parseLine(const std::string& line);

std::string sinceRequest(const std::string& symbol, int64_t sinceMs);

}  // namespace nq

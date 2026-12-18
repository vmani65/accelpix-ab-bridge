#include "protocol.h"

#include <cerrno>
#include <cstdlib>
#include <vector>

namespace nq {

namespace {

std::vector<std::string> split(const std::string& line) {
    std::vector<std::string> out;
    size_t from = 0;
    for (;;) {
        const size_t comma = line.find(',', from);
        if (comma == std::string::npos) {
            out.push_back(line.substr(from));
            return out;
        }
        out.push_back(line.substr(from, comma - from));
        from = comma + 1;
    }
}

bool toInt(const std::string& s, int64_t& out) {
    if (s.empty()) return false;
    char* end = nullptr;
    errno = 0;
    out = std::strtoll(s.c_str(), &end, 10);
    return errno == 0 && *end == '\0';
}

bool toDouble(const std::string& s, double& out) {
    if (s.empty()) return false;
    char* end = nullptr;
    errno = 0;
    out = std::strtod(s.c_str(), &end);
    return errno == 0 && *end == '\0';
}

}  // namespace

Message parseLine(const std::string& raw) {
    std::string line = raw;
    while (!line.empty() && (line.back() == '\r' || line.back() == ' ')) line.pop_back();

    Message m;
    const std::vector<std::string> f = split(line);
    if (f[0] == "H" && f.size() == 1) {
        m.type = Message::Heartbeat;
        return m;
    }
    if (f.size() < 2 || f[1].empty()) return m;
    m.symbol = f[1];

    if (f[0] == "T" && f.size() == 6) {
        if (toInt(f[2], m.ms) && toDouble(f[3], m.ltp) && toInt(f[4], m.cumVolume) &&
            toDouble(f[5], m.oi))
            m.type = Message::Tick;
    } else if (f[0] == "B" && f.size() == 10) {
        Bar& b = m.bar;
        if (toInt(f[2], b.start) && toDouble(f[3], b.open) && toDouble(f[4], b.high) &&
            toDouble(f[5], b.low) && toDouble(f[6], b.close) && toDouble(f[7], b.volume) &&
            toInt(f[8], b.cumVolume) && toDouble(f[9], b.oi))
            m.type = Message::ReplayBar;
    } else if (f[0] == "E" && f.size() == 3) {
        if (toInt(f[2], m.ms)) m.type = Message::ReplayEnd;
    }
    return m;
}

std::string sinceRequest(const std::string& symbol, int64_t sinceMs) {
    return "S," + symbol + "," + std::to_string(sinceMs) + "\n";
}

}  // namespace nq

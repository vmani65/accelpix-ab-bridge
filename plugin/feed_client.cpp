#include "feed_client.h"

#include <winsock2.h>
#include <ws2tcpip.h>

#include "log.h"

namespace nq {

namespace {

const int CONNECT_TIMEOUT_MS = 2000;
const int RETRY_PAUSE_MS = 2000;
const int POLL_MS = 250;
const ULONGLONG SILENCE_LIMIT_MS = 15000;   // heartbeats arrive every few seconds
const size_t MAX_LINE = 4096;

// Connects with a timeout so stop() is never kept waiting.
SOCKET connectTo(const std::string& host, int port) {
    addrinfo hints{};
    hints.ai_family = AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    addrinfo* info = nullptr;
    if (getaddrinfo(host.c_str(), std::to_string(port).c_str(), &hints, &info) != 0) {
        return INVALID_SOCKET;
    }
    SOCKET s = socket(info->ai_family, info->ai_socktype, info->ai_protocol);
    if (s != INVALID_SOCKET) {
        u_long nonBlocking = 1;
        ioctlsocket(s, FIONBIO, &nonBlocking);
        connect(s, info->ai_addr, static_cast<int>(info->ai_addrlen));

        fd_set writable, failed;
        FD_ZERO(&writable);
        FD_ZERO(&failed);
        FD_SET(s, &writable);
        FD_SET(s, &failed);
        timeval tv{CONNECT_TIMEOUT_MS / 1000, (CONNECT_TIMEOUT_MS % 1000) * 1000};
        const bool ok = select(0, nullptr, &writable, &failed, &tv) > 0 && FD_ISSET(s, &writable);
        if (ok) {
            u_long blocking = 0;
            ioctlsocket(s, FIONBIO, &blocking);
            int noDelay = 1;
            setsockopt(s, IPPROTO_TCP, TCP_NODELAY, reinterpret_cast<const char*>(&noDelay),
                       sizeof(noDelay));
        } else {
            closesocket(s);
            s = INVALID_SOCKET;
        }
    }
    freeaddrinfo(info);
    return s;
}

}  // namespace

void FeedClient::start(const std::string& host, int port, LineHandler onLine,
                       StateHandler onState) {
    stop();
    host_ = host;
    port_ = port;
    onLine_ = std::move(onLine);
    onState_ = std::move(onState);
    stop_ = false;
    thread_ = std::thread(&FeedClient::run, this);
}

void FeedClient::stop() {
    stop_ = true;
    if (thread_.joinable()) thread_.join();
}

void FeedClient::send(const std::string& line) {
    if (!connected_) return;
    std::lock_guard<std::mutex> guard(outboxLock_);
    outbox_.push_back(line);
}

void FeedClient::pause(int ms) const {
    for (int waited = 0; waited < ms && !stop_; waited += 100) Sleep(100);
}

void FeedClient::run() {
    WSADATA wsa;
    if (WSAStartup(MAKEWORD(2, 2), &wsa) != 0) {
        log("Winsock could not be started; the feed is unavailable.");
        return;
    }
    bool reportedDown = false;
    while (!stop_) {
        const SOCKET s = connectTo(host_, port_);
        if (s == INVALID_SOCKET) {
            if (!reportedDown) {
                log("nqTicker feed not reachable at %s:%d; retrying every %d s.", host_.c_str(),
                    port_, RETRY_PAUSE_MS / 1000);
                reportedDown = true;
            }
            pause(RETRY_PAUSE_MS);
            continue;
        }
        reportedDown = false;
        log("Connected to nqTicker feed at %s:%d.", host_.c_str(), port_);
        connected_ = true;
        onState_(true);

        session(s);

        connected_ = false;
        closesocket(s);
        {
            std::lock_guard<std::mutex> guard(outboxLock_);
            outbox_.clear();
        }
        onState_(false);
        if (!stop_) {
            log("Connection to nqTicker feed lost; reconnecting.");
            pause(RETRY_PAUSE_MS);
        }
    }
    WSACleanup();
}

// Runs one connection until it fails, goes silent, or stop() is called.
void FeedClient::session(uintptr_t socketHandle) {
    const SOCKET s = static_cast<SOCKET>(socketHandle);
    std::string pending;
    char buffer[8192];
    ULONGLONG lastReceived = GetTickCount64();

    while (!stop_) {
        std::vector<std::string> toSend;
        {
            std::lock_guard<std::mutex> guard(outboxLock_);
            toSend.swap(outbox_);
        }
        for (const std::string& line : toSend) {
            if (::send(s, line.data(), static_cast<int>(line.size()), 0) == SOCKET_ERROR) return;
        }

        fd_set readable;
        FD_ZERO(&readable);
        FD_SET(s, &readable);
        timeval tv{0, POLL_MS * 1000};
        const int ready = select(0, &readable, nullptr, nullptr, &tv);
        if (ready == SOCKET_ERROR) return;
        if (ready == 0) {
            if (GetTickCount64() - lastReceived > SILENCE_LIMIT_MS) {
                log("nqTicker feed silent for %llu s.", SILENCE_LIMIT_MS / 1000);
                return;
            }
            continue;
        }

        const int n = recv(s, buffer, sizeof(buffer), 0);
        if (n <= 0) return;
        lastReceived = GetTickCount64();
        pending.append(buffer, n);

        size_t from = 0;
        for (;;) {
            const size_t newline = pending.find('\n', from);
            if (newline == std::string::npos) break;
            onLine_(pending.substr(from, newline - from));
            from = newline + 1;
        }
        pending.erase(0, from);
        if (pending.size() > MAX_LINE) return;   // not our protocol
    }
}

}  // namespace nq

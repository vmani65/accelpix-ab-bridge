// TCP client for nqTicker's AmiBroker feed. Runs one background thread that
// connects, reads lines, and reconnects forever when the link drops.
#pragma once

#include <atomic>
#include <cstdint>
#include <functional>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

namespace nq {

class FeedClient {
public:
    using LineHandler = std::function<void(const std::string& line)>;
    using StateHandler = std::function<void(bool connected)>;

    ~FeedClient() { stop(); }

    // Both handlers are called on the client's thread.
    void start(const std::string& host, int port, LineHandler onLine, StateHandler onState);
    void stop();

    // Queues a line for sending. Dropped when not connected: requests are
    // issued again by the state handler on every new connection.
    void send(const std::string& line);

    bool connected() const { return connected_; }

private:
    void run();
    void session(uintptr_t socket);
    void pause(int ms) const;

    std::string host_;
    int port_ = 0;
    LineHandler onLine_;
    StateHandler onState_;

    std::thread thread_;
    std::atomic<bool> stop_{false};
    std::atomic<bool> connected_{false};

    std::mutex outboxLock_;
    std::vector<std::string> outbox_;
};

}  // namespace nq

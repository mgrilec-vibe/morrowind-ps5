#include "ps5benchmark.hpp"

#include <cerrno>
#include <chrono>
#include <filesystem>
#include <iostream>
#include <string>
#include <stdexcept>
#include <thread>

#include <atomic>
#include <dlfcn.h>
#include <sys/select.h>
#include <sys/socket.h>

namespace
{
std::atomic<bool> interruptSelect{false};
std::atomic<bool> interruptSend{false};
std::atomic<int> listenerSocket{-1};
std::atomic<bool> selectInterrupted{false};
std::atomic<bool> sendInterrupted{false};
}

extern "C" int select(int nfds, fd_set* readfds, fd_set* writefds, fd_set* exceptfds, timeval* timeout) noexcept
{
    using Select = int (*)(int, fd_set*, fd_set*, fd_set*, timeval*);
    static const auto realSelect = reinterpret_cast<Select>(dlsym(RTLD_NEXT, "select"));
    if (!realSelect) { errno = ENOSYS; return -1; }

    if (!interruptSelect.load(std::memory_order_relaxed) && readfds
        && listenerSocket.load(std::memory_order_relaxed) < 0)
    {
        for (int fd = 0; fd < nfds; ++fd)
            if (FD_ISSET(fd, readfds))
            {
                int unset = -1;
                listenerSocket.compare_exchange_strong(unset, fd, std::memory_order_relaxed);
                break;
            }
    }
    if (interruptSelect.load(std::memory_order_relaxed) && readfds)
    {
        const int listener = listenerSocket.load(std::memory_order_relaxed);
        bool hasClient = false;
        for (int fd = 0; fd < nfds; ++fd)
            if (fd != listener && FD_ISSET(fd, readfds)) { hasClient = true; break; }
        bool armed = true;
        if (hasClient && interruptSelect.compare_exchange_strong(armed, false, std::memory_order_relaxed))
        {
            selectInterrupted.store(true, std::memory_order_relaxed);
            errno = EINTR;
            return -1;
        }
    }
    return realSelect(nfds, readfds, writefds, exceptfds, timeout);
}

extern "C" ssize_t send(int socket, const void* buffer, size_t length, int flags) noexcept
{
    using Send = ssize_t (*)(int, const void*, size_t, int);
    static const auto realSend = reinterpret_cast<Send>(dlsym(RTLD_NEXT, "send"));
    if (!realSend) { errno = ENOSYS; return -1; }

    bool armed = true;
    if (interruptSend.compare_exchange_strong(armed, false, std::memory_order_relaxed))
    {
        sendInterrupted.store(true, std::memory_order_relaxed);
        errno = EINTR;
        return -1;
    }
    return realSend(socket, buffer, length, flags);
}

extern "C" char* realpath(const char*, char*) noexcept
{
    errno = EPERM;
    return nullptr;
}

int main(int argc, char** argv)
{
    if (argc < 2 || argc > 3) return 2;
    using namespace MWPS5Benchmark;
    using Clock = std::chrono::steady_clock;
    const std::filesystem::path root(argv[1]);
    const std::string mode = argc == 3 ? argv[2] : "";
    bool quit = false;
    bool ready = false;
    bool markerObserved = false;
    bool sawScenarioInputAfterLease = false;
    bool newGameStarted = false;
    bool staleScenarioInputObserved = false;
    bool screenshotInFlight = false;
    bool uiActionCalled = false;
    const auto gameThread = std::this_thread::get_id();
    double simulationSeconds = 0.0;
    auto markerTime = Clock::now();
    Callbacks callbacks;
    callbacks.newGame = [&] {
        if (mode == "new_game_failure") throw std::runtime_error("new game failed");
        ready = true;
        newGameStarted = true;
        if (mode == "socket_interruptions")
        {
            interruptSelect.store(true, std::memory_order_relaxed);
            interruptSend.store(true, std::memory_order_relaxed);
        }
    };
    callbacks.refreshSnapshot = [&](GameStateSnapshot& snapshot) {
        snapshot.ready = ready;
        snapshot.loading = false;
        snapshot.paused = false;
        snapshot.cellName = "Host runtime fixture";
        snapshot.simulationSeconds = simulationSeconds;
        snapshot.playerX = 11.f;
        snapshot.playerY = 22.f;
        snapshot.playerZ = 33.f;
    };
    callbacks.loadSave = [&](std::string_view) { ready = true; };
    callbacks.requestQuit = [&] { quit = true; };
    callbacks.screenshot = [&] { screenshotInFlight = true; };
    callbacks.uiAction = [&](std::string_view action) {
        if (std::this_thread::get_id() != gameThread)
            throw std::runtime_error("UI action was not dispatched on the game thread");
        if (mode == "ui_action_success" && action == "settings_scripts")
            return false;
        uiActionCalled = true;
        return true;
    };
    callbacks.screenshotBusy = [&] { return screenshotInFlight; };
    initialize(root / "benchmark.json", std::move(callbacks), root);
    const auto deadline = Clock::now() + std::chrono::seconds(60);
    const auto nanos = [](auto start, auto end) {
        return static_cast<uint64_t>(std::chrono::duration_cast<std::chrono::nanoseconds>(end - start).count());
    };
    while (!quit && Clock::now() < deadline)
    {
        const auto loopNow = Clock::now();
        if ((mode == "screenshot_capture_order" || mode == "ui_action_success")
            && screenshotInFlight && std::filesystem::exists(root / "screenshot-encoding-done"))
            screenshotInFlight = false;
        if (mode == "warmup_checkpoint" && !markerObserved
            && std::filesystem::exists(root / "checkpoint-run-start"))
        {
            markerObserved = true;
            markerTime = loopNow;
        }
        if (mode == "manual_lease" && !markerObserved
            && std::filesystem::exists(root / "manual-run-start"))
        {
            markerObserved = true;
            markerTime = loopNow;
        }
        frameStart();
        GameStateSnapshot state;
        state.ready = ready;
        state.cellName = "Host runtime fixture";
        state.simulationSeconds = simulationSeconds;
        state.playerX = mode == "warmup_checkpoint" && markerObserved
                && loopNow - markerTime >= std::chrono::milliseconds(400) ? 99.f : 11.f;
        state.playerY = 22.f;
        state.playerZ = 33.f;
        gameThreadPump(state);
        if (mode == "new_game_present" && newGameStarted)
        {
            openmw_ps5_benchmark_present(1, 123);
            openmw_ps5_benchmark_present(0, 456);
        }
        if (mode == "new_game_present" && newGameStarted
            && actionValue(Action::Forward) > 0.5f)
            staleScenarioInputObserved = true;
        if (mode == "manual_lease" && markerObserved
            && loopNow - markerTime >= std::chrono::milliseconds(200)
            && actionValue(Action::Forward) > 0.5f)
            sawScenarioInputAfterLease = true;
        const auto start = Clock::now();
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
        const auto updateEnd = Clock::now();
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
        const auto renderEnd = Clock::now();
        std::this_thread::sleep_for(std::chrono::milliseconds(1));
        const auto luaEnd = Clock::now();
        std::this_thread::sleep_for(std::chrono::milliseconds(2));
        const auto end = Clock::now();
        frameEnd(nanos(start, updateEnd), nanos(updateEnd, renderEnd), nanos(renderEnd, luaEnd), nanos(luaEnd, end));
        simulationSeconds += std::chrono::duration<double>(end - start).count();
    }
    shutdown();
    if (!quit) { std::cerr << "Runtime fixture deadline expired\n"; return 3; }
    if (mode == "ui_action_success" && !uiActionCalled)
    {
        std::cerr << "UI action callback was not dispatched\n";
        return 8;
    }
    if (inputActive()) return 4;
    if (mode == "manual_lease" && !sawScenarioInputAfterLease)
    {
        std::cerr << "Scenario input was lost when the manual lease expired\n";
        return 5;
    }
    if (staleScenarioInputObserved)
    {
        std::cerr << "Prior scenario input leaked into new-game capture\n";
        return 6;
    }
    if (mode == "socket_interruptions"
        && (!selectInterrupted.load(std::memory_order_relaxed)
            || !sendInterrupted.load(std::memory_order_relaxed)))
    {
        std::cerr << "Socket interruption was not injected into the active client\n";
        return 7;
    }
    std::cout << "Runtime handled network quit and released held input\n";
}

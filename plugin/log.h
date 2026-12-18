// Plugin log: %LOCALAPPDATA%\NqTickerPlugin\plugin.log. Only connection and
// replay events are written, never individual ticks.
#pragma once

namespace nq {

void log(const char* format, ...);

}  // namespace nq

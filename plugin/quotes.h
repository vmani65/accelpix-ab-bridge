// Conversion between the plugin's bars and AmiBroker's quotation array.
#pragma once

#include <cstdint>
#include <vector>

#include "ami.h"
#include "bars.h"

namespace nq {

// AmiBroker stores exchange (IST) time in a packed 64-bit date.
DATE_TIME_INT toAmiDate(int64_t epochMs);
int64_t fromAmiDate(DATE_TIME_INT date);

// Merges bars into AmiBroker's array, which holds nLastValid + 1 quotes in
// ascending order and has room for nSize. A bar whose minute is already in
// the array replaces it; newer bars are appended. When the array is full the
// oldest quotes are dropped. Returns the new number of valid quotes.
int mergeBars(const std::vector<Bar>& bars, Quotation* quotes, int nLastValid, int nSize);

}  // namespace nq

#pragma once
#if !defined(__cplusplus) || __cplusplus < 202302L
#error "module.hpp needs C++23: compile with -std=c++23 or newer"
#endif
#include <cstddef>
#include <cstdint>
#include <expected>
#include <span>
#include "module.h"

namespace lib {
// lib.crk:3
#ifndef __wasm__
static_assert(sizeof(::Span) == 16);
static_assert(alignof(::Span) == 8);
static_assert(offsetof(::Span, count) == 0);
static_assert(offsetof(::Span, first) == 8);
static_assert(offsetof(::Span, half) == 12);
#endif
// lib.crk:2
enum class ParseError : int32_t { Empty = 1, BadDigit = 2, TooLarge = 3 };
inline const char *message(ParseError error) { return ::lib_ParseError_message(static_cast<int32_t>(error)); }
// lib.crk:1
enum class DigitError : int32_t { Empty = 1, BadDigit = 2 };
inline const char *message(DigitError error) { return ::lib_DigitError_message(static_cast<int32_t>(error)); }
// lib.crk:10
[[nodiscard]] inline std::expected<uint32_t, ParseError> parse_number(std::span<const uint8_t> text) {
    uint32_t out{};
    if (const int32_t code = ::parse_number(text.data(), text.size(), &out)) return std::unexpected(static_cast<ParseError>(code));
    return out;
}
// lib.crk:21
[[nodiscard]] inline std::expected<::Span, ParseError> measure(std::span<const uint8_t> text) {
    ::Span out{};
    if (const int32_t code = ::measure(text.data(), text.size(), &out)) return std::unexpected(static_cast<ParseError>(code));
    return out;
}
// lib.crk:26
[[nodiscard]] inline std::expected<void, ParseError> verify(std::span<const uint8_t> text) {
    if (const int32_t code = ::verify(text.data(), text.size())) return std::unexpected(static_cast<ParseError>(code));
    return {};
}
// lib.crk:30
[[nodiscard]] inline std::expected<bool, DigitError> even(int32_t n) {
    bool out{};
    if (const int32_t code = ::even(n, &out)) return std::unexpected(static_cast<DigitError>(code));
    return out;
}
}

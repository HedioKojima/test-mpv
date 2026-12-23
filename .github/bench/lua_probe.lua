-- Deterministic LuaJIT / mpv Lua bridge benchmark for the benchmark workflow.
-- Mode "bench": run pure Lua + mpv property API microbenchmarks once at script
-- load, write key/value results, and let mpv exit after the requested frames.
-- Mode "timer": install a periodic timer during playback, record callback
-- intervals and property-query latency, and write results when playback ends.

local opts = mp.get_property_native("options/script-opts") or {}
local out_path = opts["lua_probe-out"]
local mode = opts["lua_probe-mode"] or "bench"
local interval = tonumber(opts["lua_probe-interval"] or "0.005")

local function now()
    return mp.get_time()
end

local function write_rows(path, rows)
    if not path or path == "" then
        mp.msg.error("lua_probe: missing lua_probe-out")
        return
    end
    local f, err = io.open(path, "w")
    if not f then
        mp.msg.error("lua_probe: cannot open " .. tostring(path) .. ": " .. tostring(err))
        return
    end
    for i = 1, #rows do
        f:write(tostring(rows[i][1]), "\t", tostring(rows[i][2]), "\n")
    end
    f:close()
end

local function jit_info()
    local version = "none"
    local arch = "none"
    local status = "off"
    if jit then
        version = tostring(jit.version)
        arch = tostring(jit.arch)
        if jit.status then
            local ok, flags = jit.status()
            status = tostring(ok) .. (flags and (" " .. tostring(flags)) or "")
        end
    end
    return version, arch, status
end

local function bench_arith(n)
    local x = 1.0
    local s = 0.0
    for i = 1, n do
        x = x + 0.000001 * (i % 97)
        s = s + x * 0.5
    end
    return s
end

local function bench_table(n)
    local t = {}
    for i = 1, 1024 do
        t[i] = i
    end
    local s = 0
    for i = 1, n do
        local k = (i % 1024) + 1
        local v = t[k]
        s = s + v
        t[k] = v + 1
    end
    return s
end

local function bench_string(n)
    local s = 0
    for i = 1, n do
        local x = string.format("%d:%s:%d", i % 1000, "lua", (i * 3) % 97)
        s = s + #x
    end
    return s
end

local function bench_api_num(n)
    local s = 0
    for i = 1, n do
        local v = mp.get_property_number("volume")
        if v then
            s = s + v
        end
    end
    return s
end

local function bench_api_str(n)
    local s = 0
    for i = 1, n do
        local v = mp.get_property("mpv-version")
        if v then
            s = s + #v
        end
    end
    return s
end

local function timed(fn, n)
    local c0 = os.clock()
    local w0 = now()
    local result = fn(n)
    local c1 = os.clock()
    local w1 = now()
    return c1 - c0, w1 - w0, result
end

if mode == "bench" then
    local jit_version, jit_arch, jit_status = jit_info()
    local arith_n = 40000000
    local table_n = 20000000
    local string_n = 100000
    local api_num_n = 20000
    local api_str_n = 5000

    local arith_first_c, arith_first_w = timed(bench_arith, 100000)
    local arith_warm_c, arith_warm_w = timed(bench_arith, 2000000)
    local arith_c, arith_w, arith_sum = timed(bench_arith, arith_n)

    local table_warm_c, table_warm_w = timed(bench_table, 500000)
    local table_c, table_w, table_sum = timed(bench_table, table_n)

    local string_warm_c, string_warm_w = timed(bench_string, 2000)
    local string_c, string_w, string_sum = timed(bench_string, string_n)

    local api_num_warm_c, api_num_warm_w = timed(bench_api_num, 1000)
    local api_num_c, api_num_w, api_num_sum = timed(bench_api_num, api_num_n)

    local api_str_warm_c, api_str_warm_w = timed(bench_api_str, 1000)
    local api_str_c, api_str_w, api_str_sum = timed(bench_api_str, api_str_n)

    write_rows(out_path, {
        {"mode", "bench"},
        {"lua_version", _VERSION},
        {"jit_version", jit_version},
        {"jit_arch", jit_arch},
        {"jit_status", jit_status},
        {"arith_n", arith_n},
        {"arith_first_clock_s", arith_first_c},
        {"arith_first_wall_s", arith_first_w},
        {"arith_warm_clock_s", arith_warm_c},
        {"arith_warm_wall_s", arith_warm_w},
        {"arith_clock_s", arith_c},
        {"arith_wall_s", arith_w},
        {"arith_sum", arith_sum},
        {"table_n", table_n},
        {"table_warm_clock_s", table_warm_c},
        {"table_warm_wall_s", table_warm_w},
        {"table_clock_s", table_c},
        {"table_wall_s", table_w},
        {"table_sum", table_sum},
        {"string_n", string_n},
        {"string_warm_clock_s", string_warm_c},
        {"string_warm_wall_s", string_warm_w},
        {"string_clock_s", string_c},
        {"string_wall_s", string_w},
        {"string_sum", string_sum},
        {"api_num_n", api_num_n},
        {"api_num_warm_clock_s", api_num_warm_c},
        {"api_num_warm_wall_s", api_num_warm_w},
        {"api_num_clock_s", api_num_c},
        {"api_num_wall_s", api_num_w},
        {"api_num_sum", api_num_sum},
        {"api_str_n", api_str_n},
        {"api_str_warm_clock_s", api_str_warm_c},
        {"api_str_warm_wall_s", api_str_warm_w},
        {"api_str_clock_s", api_str_c},
        {"api_str_wall_s", api_str_w},
        {"api_str_sum", api_str_sum},
    })
elseif mode == "timer" then
    local jit_version, jit_arch, jit_status = jit_info()
    local gaps = {}
    local last_t = nil
    local start_t = nil
    local stop_t = nil
    local end_t = nil
    local callback_total = 0.0
    local callback_max = 0.0
    local callback_n = 0
    local timepos_nil = 0
    local timer = nil
    local finished = false

    local function finish(reason)
        if finished then
            return
        end
        finished = true
        if timer then
            timer:kill()
            timer = nil
        end
        if not end_t then
            end_t = now()
        end
        if not stop_t then
            stop_t = end_t
        end
        local elapsed = 0.0
        if start_t then
            elapsed = stop_t - start_t
            if elapsed < 0 then
                elapsed = 0
            end
        end
        local n = #gaps
        local sum = 0.0
        local max_gap = 0.0
        for i = 1, n do
            local g = gaps[i]
            sum = sum + g
            if g > max_gap then
                max_gap = g
            end
        end
        local sorted = {}
        for i = 1, n do
            sorted[i] = gaps[i]
        end
        table.sort(sorted)
        local p95 = 0.0
        if n > 0 then
            local idx = math.ceil(n * 0.95)
            if idx < 1 then
                idx = 1
            elseif idx > n then
                idx = n
            end
            p95 = sorted[idx]
        end
        local mean_gap = 0.0
        if n > 0 then
            mean_gap = sum / n
        end
        local expected = 0.0
        if interval and interval > 0 then
            expected = elapsed / interval
        end
        local missed = 0.0
        if expected > 0 then
            missed = 1.0 - n / expected
        end
        local cb_mean = 0.0
        if callback_n > 0 then
            cb_mean = callback_total / callback_n
        end
        write_rows(out_path, {
            {"mode", "timer"},
            {"finish_reason", reason or "unknown"},
            {"lua_version", _VERSION},
            {"jit_version", jit_version},
            {"jit_arch", jit_arch},
            {"jit_status", jit_status},
            {"timer_interval_ms", (interval or 0) * 1000},
            {"timer_elapsed_s", elapsed},
            {"timer_count", n},
            {"timer_expected_count", expected},
            {"timer_missed_ratio", missed},
            {"timer_gap_mean_ms", mean_gap * 1000},
            {"timer_gap_p95_ms", p95 * 1000},
            {"timer_gap_max_ms", max_gap * 1000},
            {"timer_callback_wall_mean_ms", cb_mean * 1000},
            {"timer_callback_wall_max_ms", callback_max * 1000},
            {"timer_timepos_nil", timepos_nil},
        })
    end

    local function tick()
        local t = now()
        if last_t then
            gaps[#gaps + 1] = t - last_t
        end
        last_t = t
        local a = now()
        local tp = mp.get_property_number("time-pos")
        local b = now()
        if tp == nil then
            timepos_nil = timepos_nil + 1
        end
        local dt = b - a
        callback_total = callback_total + dt
        callback_n = callback_n + 1
        if dt > callback_max then
            callback_max = dt
        end
    end

    mp.register_event("file-loaded", function()
        if not start_t then
            start_t = now()
            last_t = start_t
            timer = mp.add_periodic_timer(interval or 0.005, tick)
        end
    end)
    mp.register_event("end-file", function()
        if not end_t then
            end_t = now()
        end
        stop_t = end_t
        finish("end-file")
    end)
    mp.register_event("shutdown", function()
        finish("shutdown")
    end)
else
    mp.msg.error("lua_probe: unknown mode " .. tostring(mode))
end
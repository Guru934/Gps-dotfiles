#!/usr/bin/env node
"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const repo = path.resolve(__dirname, "..");
const logicSource = fs
    .readFileSync(path.join(repo, "config/TapasyaLogic.js"), "utf8")
    .replace(/^\.pragma library\s*/, "");

const TapasyaLogic = {};
vm.runInNewContext(logicSource, TapasyaLogic);

const DAY = "2026-12-07";
const NEXT_DAY = "2026-12-08";
const T0 = 1796600000000;
const CFG = TapasyaLogic.defaultSettings();

// 1. Normal study progress
{
    let st = TapasyaLogic.createInitialState();
    assert.equal(st.availability, "loading");
    st = TapasyaLogic.reducePollSuccess(
        st,
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 45.0 }),
        T0,
        DAY,
        CFG
    );
    assert.equal(st.availability, "fresh");
    assert.equal(st.hasData, true);
    const d = TapasyaLogic.deriveDisplayData(st, T0 + 1000);
    assert.equal(d.isFresh, true);
    assert.equal(d.studiedMinutes, 45);
    assert.equal(d.goalMinutes, 120);
    assert.equal(d.remainingMinutes, 75);
    assert.equal(d.completionPercent, 38);
    assert.equal(d.progress, 45 / 120);
    assert.equal(d.goalCompleted, false);
    assert.equal(d.compactText, "45m");
    assert.equal(d.compactSubtext, "/2h");
    assert.equal(d.horizontalText, "45m / 2h");
    assert.equal(d.hasFocusMode, false);
    assert.equal(d.focusLabel, "Not exposed by status API");
}

// 2. Zero study time
{
    let st = TapasyaLogic.createInitialState();
    st = TapasyaLogic.reducePollSuccess(
        st,
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 0.0 }),
        T0,
        DAY,
        CFG
    );
    const d = TapasyaLogic.deriveDisplayData(st, T0);
    assert.equal(d.isFresh, true);
    assert.equal(d.studiedMinutes, 0);
    assert.equal(d.remainingMinutes, 120);
    assert.equal(d.completionPercent, 0);
    assert.equal(d.progress, 0);
    assert.equal(d.goalCompleted, false);
    assert.equal(d.compactText, "0m");
    assert.equal(d.compactSubtext, "/2h");
}

// 3. Goal completion and overshoot
{
    let st = TapasyaLogic.reducePollSuccess(
        TapasyaLogic.createInitialState(),
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 120.0 }),
        T0,
        DAY,
        CFG
    );
    let d = TapasyaLogic.deriveDisplayData(st, T0);
    assert.equal(d.goalCompleted, true);
    assert.equal(d.remainingMinutes, 0);
    assert.equal(d.overshootMinutes, 0);
    assert.equal(d.completionPercent, 100);
    assert.equal(d.progress, 1);

    st = TapasyaLogic.reducePollSuccess(
        st,
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 150.0 }),
        T0 + 5000,
        DAY,
        CFG
    );
    d = TapasyaLogic.deriveDisplayData(st, T0 + 5000);
    assert.equal(d.goalCompleted, true);
    assert.equal(d.remainingMinutes, 0);
    assert.equal(d.overshootMinutes, 30);
    assert.equal(d.completionPercent, 125);
    assert.equal(d.progress, 1);
    assert.match(d.tooltipText, /\+30 min/);
}

// 4. Missing or zero daily goal
{
    for (const payload of [
        { day: DAY, goal_minutes: 0, studied_minutes: 35.0 },
        { day: DAY, studied_minutes: 35.0 }
    ]) {
        const st = TapasyaLogic.reducePollSuccess(
            TapasyaLogic.createInitialState(),
            JSON.stringify(payload),
            T0,
            DAY,
            CFG
        );
        const d = TapasyaLogic.deriveDisplayData(st, T0);
        assert.equal(d.isFresh, true);
        assert.equal(d.hasGoal, false);
        assert.equal(d.goalMinutes, 0);
        assert.equal(d.goalCompleted, false);
        assert.equal(d.remainingMinutes, 0);
        assert.equal(d.completionPercent, null);
        assert.equal(d.progress, 0);
        assert.equal(d.compactText, "35m");
        assert.equal(d.compactSubtext, "FREE");
        assert.equal(d.horizontalText, "35m · No goal");
    }
}

// 5. Invalid JSON and malformed payloads never become fresh
{
    let st = TapasyaLogic.createInitialState();
    for (const bad of [
        "",
        "{not json",
        "[]",
        "null",
        JSON.stringify({ day: "2026-99-99", goal_minutes: 120, studied_minutes: 10 }),
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: -5 }),
        JSON.stringify({ day: DAY, goal_minutes: "120", studied_minutes: 10 }),
        JSON.stringify({ day: DAY, goal_minutes: -10, studied_minutes: 10 }),
        JSON.stringify({ day: DAY, goal_minutes: 120 })
    ]) {
        st = TapasyaLogic.reducePollSuccess(st, bad, T0, DAY, CFG);
        assert.equal(st.availability, "unavailable");
        assert.equal(st.hasData, false);
    }

    // If a fresh snapshot existed first, malformed JSON degrades to stale (never fresh)
    st = TapasyaLogic.reducePollSuccess(
        TapasyaLogic.createInitialState(),
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 25 }),
        T0,
        DAY,
        CFG
    );
    assert.equal(st.availability, "fresh");
    st = TapasyaLogic.reducePollSuccess(st, "{broken", T0 + 5000, DAY, CFG);
    assert.equal(st.availability, "stale");
    assert.equal(st.hasData, true);
}

// 6. HTTP failure, timeout, stale expiration, and daemon restart recovery
{
    let st = TapasyaLogic.createInitialState();
    // Initial daemon outage -> unavailable
    st = TapasyaLogic.reducePollFailure(st, "Daemon offline or unreachable", T0, DAY, CFG);
    assert.equal(st.availability, "unavailable");
    assert.equal(st.hasData, false);

    // Daemon starts -> fresh
    st = TapasyaLogic.reducePollSuccess(
        st,
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 40 }),
        T0 + 5000,
        DAY,
        CFG
    );
    assert.equal(st.availability, "fresh");

    // Timeout / HTTP 503 while within unavailableAfterMs -> stale
    st = TapasyaLogic.reducePollFailure(st, "Request timed out", T0 + 10000, DAY, CFG);
    assert.equal(st.availability, "stale");
    assert.equal(st.hasData, true);
    assert.equal(st.studiedMinutes, 40);

    // Tick past staleAfterMs without new failure -> stale
    let freshSt = TapasyaLogic.reducePollSuccess(
        TapasyaLogic.createInitialState(),
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 40 }),
        T0,
        DAY,
        CFG
    );
    freshSt = TapasyaLogic.evaluateTick(freshSt, T0 + CFG.staleAfterMs + 1, DAY, CFG);
    assert.equal(freshSt.availability, "stale");

    // Tick past unavailableAfterMs -> unavailable and clears stale numbers
    freshSt = TapasyaLogic.evaluateTick(freshSt, T0 + CFG.unavailableAfterMs + 1, DAY, CFG);
    assert.equal(freshSt.availability, "unavailable");
    assert.equal(freshSt.hasData, false);

    // Daemon restarts and returns fresh data -> recovers cleanly
    freshSt = TapasyaLogic.reducePollSuccess(
        freshSt,
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 42 }),
        T0 + CFG.unavailableAfterMs + 5000,
        DAY,
        CFG
    );
    assert.equal(freshSt.availability, "fresh");
    assert.equal(freshSt.hasData, true);
    assert.equal(freshSt.studiedMinutes, 42);
    assert.equal(freshSt.consecutiveFailures, 0);
}

// 7. Day rollover clears yesterday's numbers immediately
{
    let st = TapasyaLogic.reducePollSuccess(
        TapasyaLogic.createInitialState(),
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 95 }),
        T0,
        DAY,
        CFG
    );
    assert.equal(st.availability, "fresh");

    // Local clock advances to NEXT_DAY before daemon responds
    const rolled = TapasyaLogic.evaluateTick(st, T0 + 5000, NEXT_DAY, CFG);
    assert.equal(rolled.availability, "unavailable");
    assert.equal(rolled.hasData, false);
    assert.equal(rolled.dayRolledOver, true);
    assert.equal(rolled.studiedMinutes, 0);

    // Daemon briefly returns yesterday's date after midnight -> still never shown as today's progress
    const staleDay = TapasyaLogic.reducePollSuccess(
        st,
        JSON.stringify({ day: DAY, goal_minutes: 120, studied_minutes: 95 }),
        T0 + 5000,
        NEXT_DAY,
        CFG
    );
    assert.equal(staleDay.availability, "stale");
    assert.equal(staleDay.hasData, false);
    assert.equal(staleDay.dayRolledOver, true);

    // Daemon rolls over to NEXT_DAY -> fresh for new day
    const newDay = TapasyaLogic.reducePollSuccess(
        staleDay,
        JSON.stringify({ day: NEXT_DAY, goal_minutes: 120, studied_minutes: 0 }),
        T0 + 10000,
        NEXT_DAY,
        CFG
    );
    assert.equal(newDay.availability, "fresh");
    assert.equal(newDay.hasData, true);
    assert.equal(newDay.day, NEXT_DAY);
    assert.equal(newDay.studiedMinutes, 0);
    assert.equal(newDay.dayRolledOver, false);
}

// 8. Large durations stay compact and bounded
{
    assert.equal(TapasyaLogic.formatCompactDuration(0.4), "<1m");
    assert.equal(TapasyaLogic.formatCompactDuration(99), "99m");
    assert.equal(TapasyaLogic.formatCompactDuration(105), "1h45");
    assert.equal(TapasyaLogic.formatCompactDuration(600), "10h");
    assert.equal(TapasyaLogic.formatCompactDuration(1440), "24h");
    assert.equal(TapasyaLogic.formatCompactDuration(7000), "99h+");
}

// 9. Optional focus mode / override fields are honored only when validly exposed
{
    const st = TapasyaLogic.reducePollSuccess(
        TapasyaLogic.createInitialState(),
        JSON.stringify({
            day: DAY,
            goal_minutes: 120,
            studied_minutes: 20,
            mode: "soft",
            locked: true,
            override_active: true
        }),
        T0,
        DAY,
        CFG
    );
    const d = TapasyaLogic.deriveDisplayData(st, T0);
    assert.equal(d.hasFocusMode, true);
    assert.equal(d.focusMode, "soft");
    assert.equal(d.hasLockedState, true);
    assert.equal(d.locked, true);
    assert.equal(d.hasOverrideState, true);
    assert.equal(d.overrideActive, true);
    assert.match(d.focusLabel, /SOFT/);
    assert.match(d.focusLabel, /Override active/);
}

// 10. Settings resolution & loopback endpoint validation
{
    const def = TapasyaLogic.resolveSettings("");
    assert.equal(def.enabled, true);
    assert.equal(def.endpoint, "http://127.0.0.1:8765/v1/status");

    const hidden = TapasyaLogic.resolveSettings(JSON.stringify({
        hypr: { "general:gaps_in": 6 },
        tapasya: { enabled: false, endpoint: "https://example.com/steal", pollIntervalMs: 10000 }
    }));
    assert.equal(hidden.enabled, false);
    assert.equal(hidden.endpoint, "http://127.0.0.1:8765/v1/status");
    assert.equal(hidden.pollIntervalMs, 10000);

    const customLoopback = TapasyaLogic.resolveSettings({
        tapasya: { endpoint: "http://localhost:18765/v1/status" }
    });
    assert.equal(customLoopback.endpoint, "http://localhost:18765/v1/status");
}

console.log("TapasyaLogic tests passed!");

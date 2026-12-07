.pragma library

var DEFAULT_ENDPOINT = "http://127.0.0.1:8765/v1/status";
var DEFAULT_POLL_MS = 5000;
var DEFAULT_TIMEOUT_MS = 2000;
var DEFAULT_STALE_MS = 20000;
var DEFAULT_UNAVAILABLE_MS = 60000;

function localDayString(dateObj) {
    var d = dateObj instanceof Date ? dateObj : new Date();
    var y = d.getFullYear();
    var m = String(d.getMonth() + 1).padStart(2, "0");
    var day = String(d.getDate()).padStart(2, "0");
    return y + "-" + m + "-" + day;
}

function clampNumber(value, minVal, maxVal, fallback) {
    if (typeof value !== "number" || !isFinite(value)) return fallback;
    return Math.max(minVal, Math.min(maxVal, Math.round(value)));
}

function normalizeEndpoint(raw) {
    if (typeof raw !== "string") return DEFAULT_ENDPOINT;
    var trimmed = raw.trim();
    if (trimmed === "") return DEFAULT_ENDPOINT;
    var match = /^http:\/\/(127\.0\.0\.1|localhost|\[::1\])(?::(\d{1,5}))?(\/[^\s#?]*)?$/.exec(trimmed);
    if (!match) return DEFAULT_ENDPOINT;
    if (match[2] !== undefined) {
        var port = parseInt(match[2], 10);
        if (isNaN(port) || port < 1 || port > 65535) return DEFAULT_ENDPOINT;
    }
    return trimmed;
}

function defaultSettings() {
    return {
        enabled: true,
        endpoint: DEFAULT_ENDPOINT,
        pollIntervalMs: DEFAULT_POLL_MS,
        requestTimeoutMs: DEFAULT_TIMEOUT_MS,
        staleAfterMs: DEFAULT_STALE_MS,
        unavailableAfterMs: DEFAULT_UNAVAILABLE_MS
    };
}

function resolveSettings(raw) {
    var base = defaultSettings();
    if (!raw) return base;

    var parsed = raw;
    if (typeof raw === "string") {
        var trimmed = raw.trim();
        if (trimmed === "") return base;
        try {
            parsed = JSON.parse(trimmed);
        } catch (e) {
            return base;
        }
    }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return base;

    var cfg = (parsed.tapasya && typeof parsed.tapasya === "object" && !Array.isArray(parsed.tapasya))
        ? parsed.tapasya
        : (parsed.enabled !== undefined || parsed.endpoint !== undefined ? parsed : null);
    if (!cfg) return base;

    if (typeof cfg.enabled === "boolean") {
        base.enabled = cfg.enabled;
    }
    if (typeof cfg.endpoint === "string") {
        base.endpoint = normalizeEndpoint(cfg.endpoint);
    }
    if (typeof cfg.pollIntervalMs === "number") {
        base.pollIntervalMs = clampNumber(cfg.pollIntervalMs, 2000, 60000, DEFAULT_POLL_MS);
    }
    if (typeof cfg.requestTimeoutMs === "number") {
        base.requestTimeoutMs = clampNumber(cfg.requestTimeoutMs, 500, 5000, DEFAULT_TIMEOUT_MS);
    }
    if (typeof cfg.staleAfterMs === "number") {
        base.staleAfterMs = clampNumber(cfg.staleAfterMs, base.pollIntervalMs, 300000, DEFAULT_STALE_MS);
    }
    if (typeof cfg.unavailableAfterMs === "number") {
        base.unavailableAfterMs = clampNumber(cfg.unavailableAfterMs, base.staleAfterMs, 600000, DEFAULT_UNAVAILABLE_MS);
    }
    return base;
}

function isValidIsoDay(dayStr) {
    if (typeof dayStr !== "string") return false;
    var m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(dayStr);
    if (!m) return false;
    var year = parseInt(m[1], 10);
    var month = parseInt(m[2], 10);
    var day = parseInt(m[3], 10);
    if (month < 1 || month > 12 || day < 1) return false;
    var maxDays = new Date(year, month, 0).getDate();
    return day <= maxDays;
}

function parseStatusPayload(rawText, localDay) {
    if (typeof rawText !== "string" || rawText.trim() === "") {
        return { ok: false, error: "Empty response from Tapasya daemon" };
    }
    var obj;
    try {
        obj = JSON.parse(rawText);
    } catch (e) {
        return { ok: false, error: "Invalid JSON from Tapasya daemon" };
    }
    if (!obj || typeof obj !== "object" || Array.isArray(obj)) {
        return { ok: false, error: "Malformed status payload" };
    }
    if (!isValidIsoDay(obj.day)) {
        return { ok: false, error: "Missing or invalid day field" };
    }
    if (typeof obj.studied_minutes !== "number" || !isFinite(obj.studied_minutes) || obj.studied_minutes < 0) {
        return { ok: false, error: "Missing or invalid studied_minutes" };
    }

    var goalMinutes = 0;
    var hasGoal = false;
    if (obj.goal_minutes !== undefined && obj.goal_minutes !== null) {
        if (typeof obj.goal_minutes !== "number" || !isFinite(obj.goal_minutes) || obj.goal_minutes < 0) {
            return { ok: false, error: "Invalid goal_minutes" };
        }
        goalMinutes = obj.goal_minutes;
        hasGoal = goalMinutes > 0;
    }

    var focusMode = "";
    var hasFocusMode = false;
    if (typeof obj.mode === "string") {
        var normMode = obj.mode.trim().toLowerCase();
        if (normMode === "off" || normMode === "soft" || normMode === "strict" || normMode === "dry-run") {
            focusMode = normMode;
            hasFocusMode = true;
        }
    }

    var locked = false;
    var hasLockedState = false;
    if (typeof obj.locked === "boolean") {
        locked = obj.locked;
        hasLockedState = true;
    }

    var overrideActive = false;
    var overrideState = "";
    var hasOverrideState = false;
    if (typeof obj.override_active === "boolean") {
        overrideActive = obj.override_active;
        overrideState = overrideActive ? "active" : "inactive";
        hasOverrideState = true;
    } else if (obj.override && typeof obj.override === "object" && typeof obj.override.state === "string") {
        var ov = obj.override.state.trim().toLowerCase();
        if (ov === "active" || ov === "pending" || ov === "none" || ov === "inactive") {
            overrideState = ov;
            overrideActive = ov === "active";
            hasOverrideState = true;
        }
    }

    var dayMatchesToday = typeof localDay === "string" && localDay !== "" ? (obj.day === localDay) : true;

    return {
        ok: true,
        day: obj.day,
        dayMatchesToday: dayMatchesToday,
        studiedMinutes: obj.studied_minutes,
        goalMinutes: goalMinutes,
        hasGoal: hasGoal,
        focusMode: focusMode,
        hasFocusMode: hasFocusMode,
        locked: locked,
        hasLockedState: hasLockedState,
        overrideActive: overrideActive,
        overrideState: overrideState,
        hasOverrideState: hasOverrideState
    };
}

function createInitialState() {
    return {
        availability: "loading",
        hasData: false,
        day: "",
        studiedMinutes: 0,
        goalMinutes: 0,
        hasGoal: false,
        focusMode: "",
        hasFocusMode: false,
        locked: false,
        hasLockedState: false,
        overrideActive: false,
        overrideState: "",
        hasOverrideState: false,
        lastSnapshot: null,
        lastSuccessMs: 0,
        lastAttemptMs: 0,
        consecutiveFailures: 0,
        dayRolledOver: false,
        statusReason: "Connecting to Tapasya…"
    };
}

function applySnapshot(base, snap, availability, statusReason) {
    base.hasData = snap !== null;
    base.availability = availability;
    base.statusReason = statusReason;
    if (snap) {
        base.day = snap.day;
        base.studiedMinutes = snap.studiedMinutes;
        base.goalMinutes = snap.goalMinutes;
        base.hasGoal = snap.hasGoal;
        base.focusMode = snap.focusMode;
        base.hasFocusMode = snap.hasFocusMode;
        base.locked = snap.locked;
        base.hasLockedState = snap.hasLockedState;
        base.overrideActive = snap.overrideActive;
        base.overrideState = snap.overrideState;
        base.hasOverrideState = snap.hasOverrideState;
    } else {
        base.day = "";
        base.studiedMinutes = 0;
        base.goalMinutes = 0;
        base.hasGoal = false;
        base.focusMode = "";
        base.hasFocusMode = false;
        base.locked = false;
        base.hasLockedState = false;
        base.overrideActive = false;
        base.overrideState = "";
        base.hasOverrideState = false;
    }
    return base;
}

function cloneState(prev) {
    var src = prev || createInitialState();
    return {
        availability: src.availability,
        hasData: src.hasData,
        day: src.day,
        studiedMinutes: src.studiedMinutes,
        goalMinutes: src.goalMinutes,
        hasGoal: src.hasGoal,
        focusMode: src.focusMode,
        hasFocusMode: src.hasFocusMode,
        locked: src.locked,
        hasLockedState: src.hasLockedState,
        overrideActive: src.overrideActive,
        overrideState: src.overrideState,
        hasOverrideState: src.hasOverrideState,
        lastSnapshot: src.lastSnapshot,
        lastSuccessMs: src.lastSuccessMs,
        lastAttemptMs: src.lastAttemptMs,
        consecutiveFailures: src.consecutiveFailures,
        dayRolledOver: src.dayRolledOver,
        statusReason: src.statusReason
    };
}

function reducePollSuccess(prevState, rawText, nowMs, localDay, settings) {
    var cfg = settings || defaultSettings();
    var next = cloneState(prevState);
    next.lastAttemptMs = nowMs;
    var parsed = parseStatusPayload(rawText, localDay);
    if (!parsed.ok) {
        return reducePollFailure(prevState, parsed.error, nowMs, localDay, cfg);
    }
    if (!parsed.dayMatchesToday) {
        // Never present yesterday's study count as today's progress on rollover.
        next.lastSnapshot = null;
        next.lastSuccessMs = 0;
        next.consecutiveFailures = next.consecutiveFailures + 1;
        next.dayRolledOver = true;
        return applySnapshot(
            next,
            null,
            "stale",
            "Status is for " + parsed.day + "; waiting for " + localDay
        );
    }

    next.lastSnapshot = parsed;
    next.lastSuccessMs = nowMs;
    next.consecutiveFailures = 0;
    next.dayRolledOver = false;
    return applySnapshot(next, parsed, "fresh", "Connected to Tapasya");
}

function reducePollFailure(prevState, reason, nowMs, localDay, settings) {
    var cfg = settings || defaultSettings();
    var next = cloneState(prevState);
    next.lastAttemptMs = nowMs;
    next.consecutiveFailures = next.consecutiveFailures + 1;

    var snap = next.lastSnapshot;
    if (snap && localDay && snap.day !== localDay) {
        snap = null;
        next.lastSnapshot = null;
        next.lastSuccessMs = 0;
        next.dayRolledOver = true;
    }

    if (snap && next.lastSuccessMs > 0) {
        var age = Math.max(0, nowMs - next.lastSuccessMs);
        if (age <= cfg.unavailableAfterMs) {
            return applySnapshot(next, snap, "stale", reason || "Daemon unreachable");
        }
    }

    next.lastSnapshot = null;
    return applySnapshot(
        next,
        null,
        "unavailable",
        next.dayRolledOver ? ("New day (" + localDay + "); awaiting Tapasya") : (reason || "Daemon offline")
    );
}

function evaluateTick(prevState, nowMs, localDay, settings) {
    var cfg = settings || defaultSettings();
    var next = cloneState(prevState);
    var snap = next.lastSnapshot;

    if (snap && localDay && snap.day !== localDay) {
        next.lastSnapshot = null;
        next.lastSuccessMs = 0;
        next.dayRolledOver = true;
        return applySnapshot(next, null, "unavailable", "New day (" + localDay + "); awaiting Tapasya");
    }

    if (snap && next.lastSuccessMs > 0) {
        var age = Math.max(0, nowMs - next.lastSuccessMs);
        if (age > cfg.unavailableAfterMs) {
            next.lastSnapshot = null;
            return applySnapshot(next, null, "unavailable", "Tapasya status expired");
        }
        if (age > cfg.staleAfterMs && next.availability === "fresh") {
            return applySnapshot(next, snap, "stale", "Status update delayed");
        }
    }
    return next;
}

function formatCompactDuration(minutes) {
    if (typeof minutes !== "number" || !isFinite(minutes) || minutes < 0) return "--";
    if (minutes > 0 && minutes < 1) return "<1m";
    var total = Math.round(minutes);
    if (total < 100) return total + "m";
    var hours = Math.floor(total / 60);
    var rem = total % 60;
    if (hours >= 100) return "99h+";
    if (rem === 0) return hours + "h";
    if (hours < 10) return hours + "h" + (rem < 10 ? "0" : "") + rem;
    return hours + "h";
}

function formatDurationLong(minutes) {
    if (typeof minutes !== "number" || !isFinite(minutes) || minutes < 0) return "Unavailable";
    if (minutes === 0) return "0 min";
    if (minutes > 0 && minutes < 1) {
        var tenth = Math.round(minutes * 10) / 10;
        return tenth.toFixed(1) + " min";
    }
    var total = Math.round(minutes);
    if (total < 60) {
        if (Math.abs(minutes - total) >= 0.05 && minutes < 10) {
            return (Math.round(minutes * 10) / 10).toFixed(1) + " min";
        }
        return total + " min";
    }
    var hours = Math.floor(total / 60);
    var rem = total % 60;
    return rem === 0 ? (hours + "h") : (hours + "h " + rem + "m");
}

function formatAgeLabel(lastSuccessMs, nowMs) {
    if (!lastSuccessMs || lastSuccessMs <= 0 || !nowMs || nowMs < lastSuccessMs) return "";
    var sec = Math.floor((nowMs - lastSuccessMs) / 1000);
    if (sec < 5) return "just now";
    if (sec < 60) return sec + "s ago";
    var min = Math.floor(sec / 60);
    if (min < 60) return min + "m ago";
    return Math.floor(min / 60) + "h ago";
}

function deriveDisplayData(state, nowMs) {
    var st = state || createInitialState();
    var hasData = st.hasData === true;
    var hasGoal = hasData && st.hasGoal === true && st.goalMinutes > 0;
    var studied = hasData ? st.studiedMinutes : 0;
    var goal = hasGoal ? st.goalMinutes : 0;
    var remaining = hasGoal ? Math.max(0, goal - studied) : 0;
    var overshoot = hasGoal && studied > goal ? (studied - goal) : 0;
    var goalCompleted = hasGoal && studied >= goal;
    var progress = hasGoal ? Math.max(0, Math.min(1, studied / goal)) : 0;
    var completionPercent = hasGoal ? Math.round((studied / goal) * 100) : null;

    var compactText = "--";
    var compactSubtext = "";
    var horizontalText = "Tapasya offline";

    if (st.availability === "loading") {
        compactText = "…";
        compactSubtext = "";
        horizontalText = "Tapasya…";
    } else if (!hasData) {
        compactText = "--";
        compactSubtext = "OFF";
        horizontalText = st.dayRolledOver ? "New day" : "Tapasya offline";
    } else {
        compactText = formatCompactDuration(studied);
        compactSubtext = hasGoal ? ("/" + formatCompactDuration(goal)) : "FREE";
        if (st.availability === "stale") {
            horizontalText = hasGoal
                ? ("Stale · " + formatCompactDuration(studied) + " / " + formatCompactDuration(goal))
                : ("Stale · " + formatCompactDuration(studied));
        } else if (hasGoal) {
            horizontalText = formatCompactDuration(studied) + " / " + formatCompactDuration(goal);
        } else {
            horizontalText = formatCompactDuration(studied) + " · No goal";
        }
    }

    var focusLabel = "Not exposed by status API";
    if (st.hasFocusMode) {
        focusLabel = st.focusMode.toUpperCase();
        if (st.hasLockedState) {
            focusLabel += st.locked ? " (Locked)" : " (Unlocked)";
        }
    } else if (st.hasLockedState) {
        focusLabel = st.locked ? "Locked" : "Unlocked";
    }
    if (st.hasOverrideState) {
        focusLabel += st.overrideActive ? " · Override active" : (st.overrideState === "pending" ? " · Override pending" : "");
    }

    var ageText = formatAgeLabel(st.lastSuccessMs, nowMs || Date.now());
    var availabilityLabel = "Offline";
    if (st.availability === "fresh") availabilityLabel = "Live";
    else if (st.availability === "stale") availabilityLabel = ageText ? ("Stale (" + ageText + ")") : "Stale";
    else if (st.availability === "loading") availabilityLabel = "Connecting";

    var tooltipLines = [];
    if (st.availability === "loading") {
        tooltipLines.push("Tapasya Study · Connecting…");
    } else if (!hasData) {
        tooltipLines.push("Tapasya Study · Unavailable");
        if (st.statusReason) tooltipLines.push(st.statusReason);
    } else {
        var prefix = st.availability === "stale" ? "Tapasya Study (Stale)" : "Tapasya Study";
        tooltipLines.push(prefix);
        if (hasGoal) {
            tooltipLines.push("Studied: " + formatDurationLong(studied) + " / " + formatDurationLong(goal) + " (" + completionPercent + "%)");
            tooltipLines.push(goalCompleted
                ? (overshoot > 0 ? ("Goal met (+" + formatDurationLong(overshoot) + ")") : "Daily goal completed")
                : ("Remaining: " + formatDurationLong(remaining)));
        } else {
            tooltipLines.push("Studied: " + formatDurationLong(studied));
            tooltipLines.push("Daily goal: Not set");
        }
        if (st.hasFocusMode || st.hasLockedState || st.hasOverrideState) {
            tooltipLines.push("Focus: " + focusLabel);
        }
        if (st.availability === "stale" && st.statusReason) {
            tooltipLines.push(st.statusReason + (ageText ? (" · updated " + ageText) : ""));
        }
    }

    return {
        availability: st.availability,
        availabilityLabel: availabilityLabel,
        hasData: hasData,
        isFresh: st.availability === "fresh",
        isStale: st.availability === "stale",
        isUnavailable: st.availability === "unavailable",
        isLoading: st.availability === "loading",
        day: st.day,
        studiedMinutes: studied,
        goalMinutes: goal,
        hasGoal: hasGoal,
        remainingMinutes: remaining,
        overshootMinutes: overshoot,
        goalCompleted: goalCompleted,
        progress: progress,
        completionPercent: completionPercent,
        hasFocusMode: st.hasFocusMode,
        focusMode: st.focusMode,
        hasLockedState: st.hasLockedState,
        locked: st.locked,
        hasOverrideState: st.hasOverrideState,
        overrideActive: st.overrideActive,
        overrideState: st.overrideState,
        focusLabel: focusLabel,
        compactText: compactText,
        compactSubtext: compactSubtext,
        horizontalText: horizontalText,
        tooltipText: tooltipLines.join("\n"),
        statusReason: st.statusReason,
        ageText: ageText,
        dayRolledOver: st.dayRolledOver
    };
}

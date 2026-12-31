// Bloodrun approval gate for Pi. Loaded with --extension; asks before every
// tool call and before Pi's direct user-shell path. Shows the full input, has
// no time limit while the driver is connected, and denies when the answer is
// missing, false, oversized, cancelled, or the approval UI fails.

export const GATE_COMMAND = "bloodrun-approval-gate";
export const MAX_APPROVAL_BYTES = 256 * 1024;

const READ_TOOLS = new Set(["read", "grep", "find", "ls", "glob", "view"]);
const RUN_TOOLS = new Set(["bash", "powershell", "shell", "run", "exec", "terminal"]);
const CHANGE_TOOLS = new Set(["edit", "write", "patch", "apply_patch", "delete", "remove", "move"]);

function errorText(err) {
    try {
        if (err instanceof Error && err.message) return err.message;
        return String(err);
    } catch {
        return "unknown error";
    }
}

function toolKind(name) {
    if (READ_TOOLS.has(name)) return "read";
    if (RUN_TOOLS.has(name)) return "run";
    if (CHANGE_TOOLS.has(name)) return "change";
    return "tool";
}

function byteLength(text) {
    if (typeof Buffer !== "undefined" && typeof Buffer.byteLength === "function") {
        return Buffer.byteLength(text, "utf8");
    }
    if (typeof TextEncoder !== "undefined") {
        return new TextEncoder().encode(text).length;
    }
    let bytes = 0;
    for (let i = 0; i < text.length; i += 1) {
        const code = text.charCodeAt(i);
        if (code < 0x80) bytes += 1;
        else if (code < 0x800) bytes += 2;
        else if (code >= 0xd800 && code <= 0xdbff && i + 1 < text.length) {
            bytes += 4;
            i += 1;
        } else bytes += 3;
    }
    return bytes;
}

function fullText(value) {
    let text;
    if (typeof value === "string") {
        text = value;
    } else {
        try {
            text = JSON.stringify(value);
        } catch {
            return { ok: false, reason: "arguments could not be shown safely" };
        }
    }
    if (typeof text !== "string") {
        return { ok: false, reason: "arguments could not be shown safely" };
    }
    let bytes;
    try {
        bytes = byteLength(text);
    } catch {
        return { ok: false, reason: "arguments could not be measured safely" };
    }
    if (bytes > MAX_APPROVAL_BYTES) {
        return {
            ok: false,
            reason: "arguments are " + String(bytes) + " bytes, over the " + String(MAX_APPROVAL_BYTES) + "-byte approval display limit",
        };
    }
    return { ok: true, text };
}

export function createGate() {
    function ask(ui, title, message, signal) {
        if (!ui || typeof ui.confirm !== "function") {
            return Promise.resolve({ allowed: false, reason: "no approval UI is available" });
        }
        if (signal && signal.aborted) {
            return Promise.resolve({ allowed: false, reason: "cancelled" });
        }
        return new Promise((resolve) => {
            let settled = false;
            let onAbort = null;
            const finish = (value, reason) => {
                if (settled) return;
                settled = true;
                if (signal && onAbort && typeof signal.removeEventListener === "function") {
                    signal.removeEventListener("abort", onAbort);
                }
                const allowed = value === true;
                const why = allowed ? "" : (reason || "denied");
                resolve({ allowed, reason: why });
            };
            if (signal && typeof signal.addEventListener === "function") {
                onAbort = () => finish(false, "cancelled");
                signal.addEventListener("abort", onAbort, { once: true });
            }
            let pending;
            try {
                pending = ui.confirm(title, message, { signal: signal || undefined });
            } catch (err) {
                finish(false, "approval UI failed: " + errorText(err));
                return;
            }
            Promise.resolve(pending).then(
                (value) => finish(value, "denied"),
                (err) => finish(false, "approval UI failed: " + errorText(err)),
            );
        });
    }

    async function confirmToolCall(event, ctx) {
        try {
            const rawName = event && typeof event.toolName === "string" ? event.toolName : "";
            const name = rawName === "" ? "unknown" : rawName;
            const kind = toolKind(name);
            const input = event && event.input !== undefined ? event.input : {};
            const shown = fullText(input);
            if (!shown.ok) {
                return { block: true, reason: "Bloodrun approval gate: " + shown.reason };
            }
            const title = "Allow " + name + "?";
            const message = "Pi tool " + name + " (" + kind + "):\n" + shown.text;
            const result = await ask(ctx && ctx.ui, title, message, ctx && ctx.signal);
            if (result.allowed) return undefined;
            return { block: true, reason: "Bloodrun approval gate: " + result.reason };
        } catch (err) {
            return { block: true, reason: "Bloodrun approval gate failed: " + errorText(err) };
        }
    }

    function blockedBash(reason) {
        return {
            result: {
                output: "Bloodrun approval gate: " + reason,
                exitCode: 1,
                cancelled: false,
                truncated: false,
            },
        };
    }

    async function confirmUserBash(event, ctx) {
        try {
            const command = event && event.command !== undefined ? event.command : "";
            const shown = fullText(command);
            if (!shown.ok) {
                return blockedBash(shown.reason);
            }
            const title = "Allow direct shell command?";
            const message = "Pi direct shell command:\n" + shown.text;
            const result = await ask(ctx && ctx.ui, title, message, ctx && ctx.signal);
            if (result.allowed) return undefined;
            return blockedBash(result.reason);
        } catch (err) {
            return blockedBash("failed: " + errorText(err));
        }
    }

    return { ask, confirmToolCall, confirmUserBash };
}

// In a Bloodrun chat or worker, offer Bloodrun's own tools to Pi. Returns the prefix of
// their names, or "" when there are none. The name is random so no entry in a
// Pi settings file can take its place.
export function addBloodrunTools(pi, env) {
    const sock = env.BLOODRUN_SOCK;
    const token = env.BLOODRUN_TOKEN;
    const command = env.BLOODRUN_MCP_COMMAND;
    let args = ["mcp", "chat"];
    let worker = false;
    try {
        const given = JSON.parse(env.BLOODRUN_MCP_ARGS || "null");
        if (Array.isArray(given) && given.every((a) => typeof a === "string")) {
            args = given;
            worker = true;
        }
    } catch {}
    // Programs Pi starts later have no use for this, except in a worker, which
    // reports with `bloodrun task done`.
    if (!worker) delete env.BLOODRUN_TOKEN;
    if (!sock || !token || !command || typeof pi.registerMcpServer !== "function") return "";
    const name = "bloodrun_" + Math.random().toString(36).slice(2, 10);
    pi.registerMcpServer(name, {
        command,
        args,
        env: { BLOODRUN_SOCK: sock, BLOODRUN_TOKEN: token },
        exposure: "direct",
        // Waiting for a subagent can take far longer than the usual minute.
        timeout: 3600,
    });
    return "mcp__" + name + "__";
}

export default function (pi) {
    const gate = createGate();
    const own = addBloodrunTools(pi, process.env);
    // Bloodrun asks about its own tools itself, by its own permission mode.
    pi.on("tool_call", (event, ctx) => {
        if (own && typeof event?.toolName === "string" && event.toolName.startsWith(own)) return undefined;
        return gate.confirmToolCall(event, ctx);
    });
    pi.on("user_bash", (event, ctx) => gate.confirmUserBash(event, ctx));
    pi.registerCommand(GATE_COMMAND, {
        description: "Check that the Bloodrun approval gate is loaded",
        handler: async () => {},
    });
}

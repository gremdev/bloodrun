-- RPC mapping for Pi.
-- Pure Lua 5.1: no files, network, processes or host modules.
-- map(line, ctx) returns a table (or list of tables) of event tables with a `type` tag:
--   section 4: TextDelta, ThinkDelta, ToolStart, ToolArgs, ToolEnd, Usage, Done, Failed
--   driver:    Session { id } (the sessionFile), Approval { id, ... }, Ready, ReadyFailed
-- Optional globals used by the generic jsonl driver:
--   preflight()  -> get_state and get_commands lines; replies must confirm the
--                   approval gate command and emit Session before Ready
--   prompt(text) -> prompt line
--   cancel()     -> clear_queue then abort lines
--   approval(request_id, allow, message) -> extension_ui_response line

local PREFLIGHT_STATE_ID = "bloodrun-pi-state"
local PREFLIGHT_GATE_ID = "bloodrun-pi-gate"
local GATE_COMMAND = "bloodrun-approval-gate"

local prompt_seq = 0
local abort_seq = 0
local active_prompt_id = nil
local preflight_state = false
local preflight_gate = false
local preflight_done = false
local pending_error = nil
local turn_failed = false
local context_window = 0

local function reset_turn_state()
    pending_error = nil
    turn_failed = false
end

local function str_or_empty(v)
    if type(v) == "string" then return v end
    return ""
end

local function non_empty_str(v)
    local s = str_or_empty(v)
    if s ~= "" then return s end
    return nil
end

local function num_or_zero(v)
    if type(v) == "number" then return v end
    return 0
end

local function read_usage(u)
    if type(u) ~= "table" then return nil end
    return {
        type = "Usage",
        usage = {
            fresh = num_or_zero(u.input),
            cache_read = num_or_zero(u.cacheRead),
            cache_write = num_or_zero(u.cacheWrite),
            output = num_or_zero(u.output),
            reasoning = num_or_zero(u.reasoning),
        },
    }
end

local function response_state(raw, out)
    local data = raw.data
    if type(data) == "table" then
        local sf = non_empty_str(data.sessionFile)
        if sf then out[#out + 1] = { type = "Session", id = sf } end
        if type(data.model) == "table" then context_window = num_or_zero(data.model.contextWindow) end
    end
end

local function commands_include_gate(raw)
    local data = raw.data
    if type(data) ~= "table" or type(data.commands) ~= "table" then return false end
    for _, cmd in ipairs(data.commands) do
        if type(cmd) == "table" and cmd.name == GATE_COMMAND and cmd.source == "extension" then
            return true
        end
    end
    return false
end

local function map_response(raw, out)
    local cmd = str_or_empty(raw.command)
    local rid = str_or_empty(raw.id)

    if cmd == "get_state" then
        if raw.success ~= true then
            if rid == PREFLIGHT_STATE_ID then
                out[#out + 1] = {
                    type = "ReadyFailed",
                    message = "pi get_state failed: " .. (non_empty_str(raw.error) or "unknown error"),
                }
            end
            return
        end
        response_state(raw, out)
        if rid == PREFLIGHT_STATE_ID then
            preflight_state = true
            if preflight_gate and not preflight_done then
                preflight_done = true
                out[#out + 1] = { type = "Ready" }
            end
        end
        return
    end

    if rid == PREFLIGHT_GATE_ID and cmd == "get_commands" then
        if raw.success ~= true then
            out[#out + 1] = {
                type = "ReadyFailed",
                message = "pi get_commands failed: " .. (non_empty_str(raw.error) or "unknown error"),
            }
            return
        end
        if not commands_include_gate(raw) then
            out[#out + 1] = {
                type = "ReadyFailed",
                message = "the approval gate extension did not report its command",
            }
            return
        end
        preflight_gate = true
        if preflight_state and not preflight_done then
            preflight_done = true
            out[#out + 1] = { type = "Ready" }
        end
        return
    end

    if cmd == "prompt" and rid ~= "" and rid == active_prompt_id then
        if raw.success ~= true then
            local msg = non_empty_str(raw.error) or "prompt was refused before it started"
            active_prompt_id = nil
            out[#out + 1] = { type = "Failed", message = msg }
            return
        end
        local disposition = ""
        if type(raw.data) == "table" then
            disposition = str_or_empty(raw.data.disposition)
        end
        if disposition == "handled" then
            active_prompt_id = nil
            out[#out + 1] = { type = "Done", reason = "end_turn" }
        end
        return
    end
end

local FIRE_AND_FORGET_UI = {
    notify = true,
    setStatus = true,
    setWidget = true,
    setTitle = true,
    set_editor_text = true,
}

local function map_extension_ui(raw)
    local id = non_empty_str(raw.id)
    if not id then return nil end
    local method = str_or_empty(raw.method)
    if method == "confirm" then
        local title = str_or_empty(raw.title)
        local message = str_or_empty(raw.message)
        local input = { method = "confirm", title = title, message = message }
        if type(raw.timeout) == "number" then input.timeout = raw.timeout end
        return {
            type = "Approval",
            id = id,
            tool = title ~= "" and title or "confirm",
            input = input,
            description = message,
        }
    end
    if FIRE_AND_FORGET_UI[method] then return nil end
    -- Select, input, editor and any future dialog cannot be answered from
    -- the approval box: cancel it immediately so the turn cannot hang.
    return {
        type = "Reply",
        line = {
            type = "extension_ui_response",
            id = id,
            cancelled = true,
        },
    }
end

function map(raw, ctx)
    if type(raw) ~= "table" then return nil end
    local kind = raw.type

    if kind == "response" then
        local out = {}
        map_response(raw, out)
        return out
    end

    if kind == "agent_start" then
        reset_turn_state()
        return {}
    end

    if kind == "agent_settled" then
        active_prompt_id = nil
        if raw.aborted == true then
            reset_turn_state()
            return { type = "Done", reason = "other", cancelled = true }
        end
        if turn_failed then
            return {}
        end
        if pending_error then
            local message = pending_error
            pending_error = nil
            turn_failed = true
            return { type = "Failed", message = message }
        end
        reset_turn_state()
        return { type = "Done", reason = "end_turn" }
    end

    if kind == "auto_retry_start" then
        return {}
    end

    if kind == "auto_retry_end" then
        if raw.success == true then
            pending_error = nil
            turn_failed = false
            return {}
        end
        local message = non_empty_str(raw.finalError) or non_empty_str(raw.errorMessage) or pending_error or "Unknown error"
        reset_turn_state()
        turn_failed = true
        return { type = "Failed", message = message }
    end

    if kind == "message_update" then
        local ev = raw.assistantMessageEvent
        if type(ev) ~= "table" then return nil end
        if ev.type == "text_delta" then
            local text = non_empty_str(ev.delta)
            if text then return { type = "TextDelta", text = text } end
        elseif ev.type == "thinking_delta" then
            local text = non_empty_str(ev.delta)
            if text then return { type = "ThinkDelta", text = text } end
        end
        return {}
    end

    if kind == "message_end" then
        local msg = raw.message
        if type(msg) == "table" and msg.role == "assistant" then
            local out = {}
            local usage = read_usage(msg.usage)
            if usage then
                out[#out + 1] = usage
                local u = usage.usage
                local used = u.fresh + u.cache_read + u.cache_write + u.output
                if used > 0 then out[#out + 1] = { type = "Context", used = used, size = context_window } end
            end
            if msg.stopReason == "error" then
                pending_error = non_empty_str(msg.errorMessage) or "Unknown error"
            elseif msg.stopReason ~= "aborted" then
                pending_error = nil
                turn_failed = false
            end
            return out
        end
        return {}
    end

    if kind == "tool_execution_start" then
        local id = non_empty_str(raw.toolCallId)
        if not id then return nil end
        local args = raw.args
        if type(args) ~= "table" then args = {} end
        return {
            { type = "ToolStart", id = id, name = str_or_empty(raw.toolName) },
            { type = "ToolArgs", id = id, input = args },
        }
    end

    if kind == "tool_execution_end" then
        local id = non_empty_str(raw.toolCallId)
        if id then
            local out = {}
            local result = raw.result
            if type(result) == "table" or raw.isError == true then
                local parts = {}
                if type(result) == "table" and type(result.content) == "table" then
                    for _, part in ipairs(result.content) do
                        if type(part) == "table" and part.type == "text" and type(part.text) == "string" then
                            parts[#parts + 1] = part.text
                        end
                    end
                end
                out[#out + 1] = { type = "ToolOutput", id = id, text = table.concat(parts, "\n"), error = raw.isError == true }
            end
            out[#out + 1] = { type = "ToolEnd", id = id }
            return out
        end
        return nil
    end

    if kind == "extension_ui_request" then
        return map_extension_ui(raw) or {}
    end

    if kind == "agent_end" or kind == "turn_start" or kind == "turn_end"
        or kind == "message_start" or kind == "tool_execution_update" or kind == "thinking_level_changed"
        or kind == "bash_execution_update" or kind == "auto_compaction_start" or kind == "auto_compaction_end" then return {} end

    return nil
end

function preflight()
    preflight_state = false
    preflight_gate = false
    preflight_done = false
    active_prompt_id = nil
    reset_turn_state()
    return {
        { id = PREFLIGHT_STATE_ID, type = "get_state" },
        { id = PREFLIGHT_GATE_ID, type = "get_commands" },
    }
end

function prompt(text)
    prompt_seq = prompt_seq + 1
    active_prompt_id = "bloodrun-prompt-" .. tostring(prompt_seq)
    reset_turn_state()
    return {
        id = active_prompt_id,
        type = "prompt",
        message = text,
    }
end

function cancel()
    abort_seq = abort_seq + 1
    return {
        { type = "clear_queue" },
        { id = "bloodrun-abort-" .. tostring(abort_seq), type = "abort" },
    }
end

function approval(request_id, allow, message)
    return {
        type = "extension_ui_response",
        id = request_id,
        confirmed = allow == true,
    }
end

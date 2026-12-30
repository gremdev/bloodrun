-- Stream-json mapping for Claude Code.
-- Pure Lua 5.1: no files, network, processes or host modules.
-- map(line, ctx) returns a table (or list of tables) of event tables with a `type` tag:
--   section 4: TextDelta, ThinkDelta, ToolStart, ToolArgs, ToolEnd, Usage, Done, Failed
--   driver:    Session { id }, Approval { id, ... }, ApprovalCancelled { id }
-- ctx is optional ({ cancel_requested = bool }); this script also tracks its own
-- interrupt request ids so real errors are never mistaken for cancels.
-- Optional globals used by the generic jsonl driver:
--   prompt(text) -> line table(s) to write to stdin
--   cancel()     -> control_request interrupt line table(s)
--   approval(request_id, allow, message) -> control_response line table(s)

local open_tools = {}
local streamed_messages = {}
local interrupt_seq = 0
local pending_interrupts = {}
local interrupt_acked = false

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

local function emit_stream_event(raw, out)
    local ev = raw.event
    if type(ev) ~= "table" then return end
    local et = ev.type
    local api_id = non_empty_str(raw.api_message_id)
    if api_id then streamed_messages[api_id] = true end

    if et == "content_block_start" then
        local cb = ev.content_block
        if type(cb) == "table" and cb.type == "tool_use" then
            local tid = str_or_empty(cb.id)
            local idx = num_or_zero(ev.index)
            open_tools[idx] = tid
            out[#out + 1] = { type = "ToolStart", id = tid, name = str_or_empty(cb.name) }
        end
    elseif et == "content_block_delta" then
        local d = ev.delta
        if type(d) ~= "table" then return end
        if d.type == "text_delta" then
            local t = non_empty_str(d.text)
            if t then out[#out + 1] = { type = "TextDelta", text = t } end
        elseif d.type == "thinking_delta" then
            local t = non_empty_str(d.thinking)
            if t then out[#out + 1] = { type = "ThinkDelta", text = t } end
        elseif d.type == "input_json_delta" then
            local part = str_or_empty(d.partial_json)
            local idx = num_or_zero(ev.index)
            local tid = open_tools[idx]
            if tid and part ~= "" then
                out[#out + 1] = { type = "ToolArgs", id = tid, args = part }
            end
        end
    elseif et == "content_block_stop" then
        local idx = num_or_zero(ev.index)
        local tid = open_tools[idx]
        open_tools[idx] = nil
        if tid then
            out[#out + 1] = { type = "ToolEnd", id = tid }
        end
    end
end

local function emit_assistant_blocks(msg, out)
    local content = msg.content
    if type(content) ~= "table" then return end
    for _, block in ipairs(content) do
        if type(block) == "table" then
            if block.type == "text" then
                local t = non_empty_str(block.text)
                if t then out[#out + 1] = { type = "TextDelta", text = t } end
            elseif block.type == "thinking" then
                local t = non_empty_str(block.thinking)
                if t then out[#out + 1] = { type = "ThinkDelta", text = t } end
            elseif block.type == "tool_use" then
                local tid = str_or_empty(block.id)
                out[#out + 1] = { type = "ToolStart", id = tid, name = str_or_empty(block.name) }
                out[#out + 1] = { type = "ToolArgs", id = tid, input = block.input }
                out[#out + 1] = { type = "ToolEnd", id = tid }
            end
        end
    end
end

local function read_usage(u)
    if type(u) ~= "table" then return nil end
    local reasoning = 0
    if type(u.output_tokens_details) == "table" then
        reasoning = num_or_zero(u.output_tokens_details.thinking_tokens)
    end
    return {
        type = "Usage",
        usage = {
            fresh = num_or_zero(u.input_tokens),
            cache_read = num_or_zero(u.cache_read_input_tokens),
            cache_write = num_or_zero(u.cache_creation_input_tokens),
            output = num_or_zero(u.output_tokens),
            reasoning = reasoning,
        },
    }
end

function map(raw, ctx)
    if type(raw) ~= "table" then return nil end
    local kind = raw.type

    if kind == "system" then
        if raw.subtype == "init" then
            local sid = non_empty_str(raw.session_id)
            if sid then return { type = "Session", id = sid } end
        end
        return {}
    end

    if kind == "stream_event" then
        local out = {}
        emit_stream_event(raw, out)
        return out
    end

    if kind == "assistant" then
        local msg = raw.message
        if type(msg) ~= "table" then return {} end
        local mid = non_empty_str(msg.id)
        if mid and streamed_messages[mid] then
            -- Already emitted token/tool deltas from stream_event for this message.
            return {}
        end
        local out = {}
        emit_assistant_blocks(msg, out)
        return out
    end

    if kind == "user" then
        local out = {}
        local content = type(raw.message) == "table" and raw.message.content
        if type(content) == "table" then
            for _, block in ipairs(content) do
                if type(block) == "table" and block.type == "tool_result" then
                    local id = non_empty_str(block.tool_use_id)
                    local text = block.content
                    if type(text) == "table" then
                        local parts = {}
                        for _, part in ipairs(text) do
                            if type(part) == "table" and part.type == "text" and type(part.text) == "string" then
                                parts[#parts + 1] = part.text
                            end
                        end
                        text = table.concat(parts, "\n")
                    end
                    if id then out[#out + 1] = { type = "ToolOutput", id = id, text = str_or_empty(text), error = block.is_error == true } end
                end
            end
        end
        return out
    end

    if kind == "control_response" then
        local resp = raw.response
        if type(resp) == "table" then
            local rid = non_empty_str(resp.request_id)
            if rid and pending_interrupts[rid] then
                pending_interrupts[rid] = nil
                if resp.subtype == "success" then
                    interrupt_acked = true
                end
            end
        end
        return {}
    end

    if kind == "control_cancel_request" then
        local rid = non_empty_str(raw.request_id)
        if rid then return { type = "ApprovalCancelled", id = rid } end
        return {}
    end

    if kind == "control_request" then
        local req = raw.request
        if type(req) == "table" and req.subtype == "can_use_tool" then
            local rid = non_empty_str(raw.request_id)
            if not rid then return {} end
            return {
                type = "Approval",
                id = rid,
                tool = str_or_empty(req.tool_name),
                input = req.input,
                description = str_or_empty(req.description),
                tool_use_id = str_or_empty(req.tool_use_id),
            }
        end
        return {}
    end

    if kind == "result" then
        local out = {}
        local sid = non_empty_str(raw.session_id)
        if sid then out[#out + 1] = { type = "Session", id = sid } end

        -- Only a successful control_response for an interrupt we asked for in
        -- this turn counts as cancelling the abort. A refused interrupt or a
        -- response for another request id never turns an abort into a cancel.
        local was_cancel_requested = interrupt_acked
        -- Prune per-turn tracking state now that the turn has ended.
        open_tools = {}
        streamed_messages = {}
        interrupt_acked = false
        pending_interrupts = {}

        -- Only interrupt-caused terminal results are cancellations. Both shapes
        -- were observed live: mid-stream interrupt ends with terminal_reason
        -- "aborted_streaming" (stop_reason null), and interrupt during a pending
        -- approval ends with terminal_reason "aborted_tools" (stop_reason
        -- "tool_use") after control_cancel_request for that permission request.
        -- A real error (e.g. api_error, not logged in, error_max_turns) or an
        -- unexpected abort with no cancel requested is always Failed.
        local aborted_terminal = raw.subtype == "error_during_execution"
            and (raw.terminal_reason == "aborted_streaming" or raw.terminal_reason == "aborted_tools")
        if aborted_terminal and was_cancel_requested then
            local usage = read_usage(raw.usage)
            if usage then out[#out + 1] = usage end
            out[#out + 1] = { type = "Done", reason = "other", cancelled = true }
            return out
        end

        if raw.is_error == true or raw.subtype ~= "success" then
            local message = str_or_empty(raw.result)
            if message == "" and type(raw.errors) == "table" then
                message = str_or_empty(raw.errors[1])
            end
            if message == "" then message = str_or_empty(raw.subtype) end
            if message == "" then message = "turn failed" end
            out[#out + 1] = { type = "Failed", message = message }
            return out
        end

        -- A turn that already completed cleanly before the interrupt arrived
        -- keeps its normal Done and Usage (not rewritten as a cancellation).
        local usage = read_usage(raw.usage)
        if usage then out[#out + 1] = usage end
        out[#out + 1] = { type = "Done", reason = str_or_empty(raw.stop_reason) }
        return out
    end

    if kind == "rate_limit_event" or kind == "keep_alive" then return {} end

    return nil
end

function prompt(text)
    streamed_messages = {}
    open_tools = {}
    interrupt_acked = false
    pending_interrupts = {}
    return {
        type = "user",
        message = {
            role = "user",
            content = { { type = "text", text = text } },
        },
    }
end

function cancel()
    interrupt_seq = interrupt_seq + 1
    local rid = "bloodrun-int-" .. tostring(interrupt_seq)
    pending_interrupts[rid] = true
    return {
        type = "control_request",
        request_id = rid,
        request = { subtype = "interrupt" },
    }
end

function approval(request_id, allow, message)
    local resp
    if allow then
        resp = { behavior = "allow" }
    else
        local why = message
        if type(why) ~= "string" or why == "" then why = "Denied by user" end
        resp = { behavior = "deny", message = why }
    end
    return {
        type = "control_response",
        response = {
            subtype = "success",
            request_id = request_id,
            response = resp,
        },
    }
end

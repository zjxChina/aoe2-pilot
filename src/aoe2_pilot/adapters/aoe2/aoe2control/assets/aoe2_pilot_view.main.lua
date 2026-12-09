-- The Agent Bridge handles all unit orders. This module reads and moves the camera.
function Init()
    if GetAssignedPlayerId() == 1 then
        if not IPC.StartServer("AoE2PilotViewV1.P1") then
            Log("AoE2 Pilot view: could not start its camera pipe")
        end
    end
end

function End()
    IPC.StopServer()
end

function Update()
    if not IPC.HasMessages() then
        return
    end
    for _, raw in ipairs(IPC.GetMessages()) do
        local request = ParseJSON(raw)
        if type(request) == "table" and type(request.nonce) == "string" then
            local reply = {version = 1, nonce = request.nonce, ok = false}
            if request.operation == "read" then
                local position, zoom = GetCameraPosition(), GetZoom()
                if position and zoom and zoom > 0 then
                    reply.x, reply.y, reply.zoom = position.x, position.y, zoom
                    reply.ok = true
                end
            elseif request.operation == "move" and type(request.x) == "number" and
                   type(request.y) == "number" and request.x >= 0 and request.y >= 0 then
                SetCameraPosition(Vector2(request.x, request.y))
                reply.ok = true
            end
            IPC.Send(reply)
        end
    end
end

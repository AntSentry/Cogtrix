         await websocket.close(code=4001)
         return

     try:
         claims = _decode_jwt(raw_token)
     except Exception:
         await websocket.close(code=4001)
         return

     if claims.get("role") not in ("admin", "superadmin"):
         await websocket.close(code=4003)
         return
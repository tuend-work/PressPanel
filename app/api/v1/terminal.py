import asyncio
import os
import pty
import select
import fcntl
import termios
import struct
import secrets
import time
import json
import re
from typing import Dict, Any, Optional
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query, Depends, HTTPException, status
from app.core.security import decode_token
from app.api.deps import get_current_user
from app.db.session import get_db_connection

router = APIRouter(prefix="/terminal", tags=["SSH Web Terminal"])

@router.post("/ticket")
async def create_terminal_ticket(current_user: dict = Depends(get_current_user)):
    role = (current_user.get("role") or "").lower()
    is_allowed_app = role == "application" or bool(current_user.get("web_domain_id"))
    if role != "admin" and not is_allowed_app:
        raise HTTPException(status_code=403, detail="Chỉ Admin và tài khoản Web Application được cấp quyền mới có thể sử dụng Web Terminal SSH.")
    now = time.time()
    ticket = secrets.token_urlsafe(24)
    db = await get_db_connection()
    try:
        await db.execute("CREATE TABLE IF NOT EXISTS terminal_tickets (ticket TEXT PRIMARY KEY, user_json TEXT, exp REAL)")
        await db.execute("DELETE FROM terminal_tickets WHERE exp < ?", (now,))
        await db.execute(
            "INSERT INTO terminal_tickets (ticket, user_json, exp) VALUES (?, ?, ?)",
            (ticket, json.dumps(current_user), now + 30.0)
        )
        await db.commit()
    finally:
        await db.close()
    return {"ticket": ticket, "expires_in": 30}

@router.websocket("/ws")
async def terminal_websocket(
    websocket: WebSocket,
    ticket: Optional[str] = Query(None),
    token: Optional[str] = Query(None),
    target_user: Optional[str] = Query(None)
):
    """
    WebSocket Terminal giả lập PTY an toàn:
    - Admin: Spawn bash dưới user root (hoặc caged application user nếu chỉ định)
    - Application: Spawn caged shell dưới danh tính Linux của chính website đó
    - User: Tắt hoàn toàn tính năng Terminal SSH (chỉ quản lý trên Panel)
    """
    await websocket.accept()

    user_id = None
    is_admin = False
    is_web_user = False
    web_domain_id = None
    web_user_name = None

    if ticket:
        t_row = None
        db_t = await get_db_connection()
        try:
            await db_t.execute("CREATE TABLE IF NOT EXISTS terminal_tickets (ticket TEXT PRIMARY KEY, user_json TEXT, exp REAL)")
            cur_t = await db_t.execute("SELECT user_json, exp FROM terminal_tickets WHERE ticket = ?", (ticket,))
            t_row = await cur_t.fetchone()
            if t_row:
                await db_t.execute("DELETE FROM terminal_tickets WHERE ticket = ?", (ticket,))
                await db_t.commit()
        finally:
            await db_t.close()

        if not t_row:
            await websocket.send_text("\r\n\x1b[31m[Lỗi] Vé phiên Terminal không hợp lệ hoặc đã sử dụng!\x1b[0m\r\n")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

        if time.time() <= float(t_row["exp"]):
            u_obj = json.loads(t_row["user_json"])
            user_id = u_obj["id"]
            is_admin = (u_obj.get("role") == "admin" or u_obj.get("username") == "admin")
            is_web_user = (u_obj.get("role") == "application" or bool(u_obj.get("web_domain_id")))
            web_domain_id = u_obj.get("web_domain_id")
            web_user_name = u_obj.get("web_user_name") or u_obj.get("username")
        else:
            await websocket.send_text("\r\n\x1b[31m[Lỗi] Vé phiên Terminal đã hết hạn!\x1b[0m\r\n")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    elif token:
        payload = decode_token(token)
        if not payload or "sub" not in payload:
            await websocket.send_text("\r\n\x1b[31m[Lỗi] Token xác thực không hợp lệ hoặc đã hết hạn!\x1b[0m\r\n")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        user_id = int(payload["sub"])
        db = await get_db_connection()
        cursor = await db.execute("SELECT id, username, role, status FROM users WHERE id = ?", (user_id,))
        user = await cursor.fetchone()
        await db.close()
        if not user or user["status"] == "suspended":
            await websocket.send_text("\r\n\x1b[31m[Lỗi] Tài khoản không tồn tại hoặc đã bị tạm khóa!\x1b[0m\r\n")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        is_admin = (user["role"] == "admin" or user["username"] == "admin")
        is_web_user = (payload.get("role") == "application" or bool(payload.get("web_domain_id")))
        web_domain_id = payload.get("web_domain_id")
        web_user_name = payload.get("web_user_name") or user["username"]
    else:
        await websocket.send_text("\r\n\x1b[31m[Lỗi] Thiếu vé xác thực Terminal!\x1b[0m\r\n")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    # Xác định user mục tiêu trên Linux
    db = await get_db_connection()
    if is_web_user:
        # Website User / Application: Kết nối bằng quyền Linux user của website trong Cage cách ly
        dom_row = None
        if web_domain_id:
            cur_dom = await db.execute("SELECT id, domain_name, status, allow_ssh, linux_user FROM domains WHERE id = ? LIMIT 1", (web_domain_id,))
            dom_row = await cur_dom.fetchone()
        elif web_user_name:
            cur_dom = await db.execute("SELECT id, domain_name, status, allow_ssh, linux_user FROM domains WHERE linux_user = ? OR REPLACE(REPLACE(LOWER(domain_name), '.', ''), '-', '') = ? LIMIT 1", (web_user_name, re.sub(r'[^a-z0-9]', '', str(web_user_name).lower())))
            dom_row = await cur_dom.fetchone()
        if not dom_row:
            await db.close()
            await websocket.send_text("\r\n\x1b[31m[Lỗi] Không tìm thấy Web Application mục tiêu cho phiên Terminal.\x1b[0m\r\n")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        if (dom_row["status"] or "active") != "active" or int(dom_row["allow_ssh"] or 0) != 1:
            await db.close()
            await websocket.send_text("\r\n\x1b[31m[Chính sách bảo mật] Tài khoản Web Application chưa được cấp quyền SSH hoặc website đang bị tạm khóa.\x1b[0m\r\n")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        if dom_row["linux_user"]:
            web_user_name = dom_row["linux_user"]
        elif not web_user_name:
            web_user_name = re.sub(r'[^a-z0-9]', '', str(dom_row["domain_name"] or "").lower())
        target_username = web_user_name
    elif is_admin:
        if target_user and target_user != "root":
            t_clean = target_user.strip()
            # Kiểm tra xem target_user có phải là domain_name không
            cursor = await db.execute("""
                SELECT d.domain_name, d.linux_user, d.status, d.allow_ssh, u.username 
                FROM domains d 
                JOIN users u ON d.user_id = u.id 
                WHERE d.domain_name = ?
            """, (t_clean,))
            d_row = await cursor.fetchone()
            if d_row:
                if (d_row["status"] or "active") != "active" or int(d_row["allow_ssh"] or 0) != 1:
                    await db.close()
                    await websocket.send_text("\r\n\x1b[31m[Chính sách bảo mật] Web Application này đang khóa SSH hoặc bị tạm khóa.\x1b[0m\r\n")
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                    return
                target_username = d_row["linux_user"] or re.sub(r'[^a-z0-9]', '', str(d_row["domain_name"] or "").lower()) or d_row["username"]
            else:
                cursor = await db.execute("SELECT username, role, status, allow_ssh FROM users WHERE username = ?", (t_clean,))
                u_row = await cursor.fetchone()
                if u_row:
                    if (u_row["role"] or "") in ("reseller", "user"):
                        await db.close()
                        await websocket.send_text("\r\n\x1b[31m[Chính sách bảo mật] Tài khoản Reseller / User Hosting không có quyền truy cập SSH/Terminal.\x1b[0m\r\n")
                        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                        return
                    target_username = u_row["username"]
                else:
                    await db.close()
                    await websocket.send_text("\r\n\x1b[31m[Lỗi] Không tìm thấy tài khoản hoặc domain mục tiêu hợp lệ!\x1b[0m\r\n")
                    await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                    return
        else:
            target_username = "root"
    else:
        await db.close()
        # Hosting User: Tắt tính năng, tắt quyền SSH
        await websocket.send_text("\r\n\x1b[31m[Chính sách bảo mật] Tài khoản Hosting User bị tắt tính năng Terminal SSH. Chỉ Quản trị viên (Admin) và Tài khoản Website User mới có quyền truy cập Terminal.\x1b[0m\r\n")
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    vm_row = None
    try:
        from app.services.vm_ssh_service import get_running_vm_for_actor, connect_vm_ssh
        actor_ctx = {
            "role": "application" if is_web_user else ("admin" if is_admin else "user"),
            "web_domain_id": web_domain_id,
            "id": user_id,
        }
        vm_target = (dom_row["linux_user"] if is_web_user and dom_row else None) or (target_user if (is_admin and target_user and target_user != "root") else None)
        vm_row = await get_running_vm_for_actor(db, actor_ctx, target_user=vm_target)
    except Exception as vm_lookup_exc:
        import logging
        logging.getLogger("presspanel.terminal").warning("VM lookup error: %s", vm_lookup_exc)
        vm_row = None

    await db.close()

    if vm_row and vm_row.get("ip_addr"):
        loop = asyncio.get_running_loop()
        ssh_client = None
        chan = None
        try:
            ssh_client = await loop.run_in_executor(None, connect_vm_ssh, vm_row["ip_addr"])
            chan = ssh_client.invoke_shell(term="xterm-256color", width=100, height=30)
            chan.setblocking(0)
        except Exception as vm_exc:
            if ssh_client:
                ssh_client.close()
            await websocket.send_text(f"\r\n\x1b[31m[Lỗi] Không thể kết nối SSH vào MicroVM {vm_row.get('vm_uuid')}: {str(vm_exc)}\x1b[0m\r\n")
            await websocket.close()
            return

        vm_closed = False

        async def vm_ssh_reader():
            nonlocal vm_closed
            while not vm_closed:
                try:
                    if chan.recv_ready():
                        chunk = chan.recv(4096)
                        if not chunk:
                            break
                        await websocket.send_text(chunk.decode("utf-8", errors="replace"))
                    elif chan.exit_status_ready():
                        break
                    else:
                        await asyncio.sleep(0.02)
                except Exception:
                    break
            vm_closed = True

        vm_reader_task = asyncio.create_task(vm_ssh_reader())
        try:
            while not vm_closed and not chan.closed:
                msg = await websocket.receive_text()
                try:
                    if msg.startswith("{") and '"resize"' in msg:
                        obj = json.loads(msg)
                        if "resize" in obj and isinstance(obj["resize"], list) and len(obj["resize"]) == 2:
                            cols, rows = int(obj["resize"][0]), int(obj["resize"][1])
                            chan.resize_pty(width=max(20, cols), height=max(5, rows))
                            continue
                except Exception:
                    pass
                chan.send(msg)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            vm_closed = True
            vm_reader_task.cancel()
            try:
                if chan:
                    chan.close()
            except Exception:
                pass
            try:
                if ssh_client:
                    ssh_client.close()
            except Exception:
                pass
        return

    # Tìm đường dẫn script cage_terminal
    cage_script = "/opt/presspanel/scripts/cage_terminal.sh"
    if not os.path.exists(cage_script):
        dev_cage = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "scripts", "cage_terminal.sh")
        if os.path.exists(dev_cage):
            cage_script = dev_cage

    if target_username == "root":
        home_dir = "/root" if os.path.exists("/root") else "/"
        if os.getuid() == 0:
            shell_cmd = ["/bin/bash", "--login"]
            spawn_cwd = home_dir if (os.path.isdir(home_dir) and os.access(home_dir, os.X_OK)) else "/"
        else:
            shell_cmd = [
                "sudo", "-n", "-u", "root", "-H",
                "env", "TERM=xterm-256color", "LANG=en_US.UTF-8",
                "HOME=/root", "USER=root", "LOGNAME=root", "SHELL=/bin/bash",
                "/bin/bash", "-c", "cd /root 2>/dev/null || cd /; exec /bin/bash --login",
            ]
            spawn_cwd = "/"
    else:
        home_dir = f"/home/{target_username}" if os.path.exists(f"/home/{target_username}") else "/"
        if os.path.exists(cage_script):
            if os.getuid() == 0:
                shell_cmd = [cage_script, target_username]
            else:
                shell_cmd = ["sudo", "-n", cage_script, target_username]
        else:
            await websocket.send_text("\r\n\x1b[31m[Chính sách bảo mật] Không tìm thấy môi trường cách ly Terminal (cage_terminal.sh).\x1b[0m\r\n")
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
        spawn_cwd = home_dir if (os.path.isdir(home_dir) and os.access(home_dir, os.X_OK)) else "/"

    # Mở PTY (Pseudo-Terminal)
    try:
        master_fd, slave_fd = pty.openpty()
        # Đảm bảo slave_fd chỉ có quyền đọc/ghi cho chủ sở hữu (0o600)
        try:
            slave_name = os.ttyname(slave_fd)
            os.chmod(slave_name, 0o600)
        except Exception:
            pass
    except Exception as e:
        await websocket.send_text(f"\r\n\x1b[31m[Lỗi] Không thể khởi tạo Terminal PTY: {str(e)}\x1b[0m\r\n")
        await websocket.close()
        return

    # Đặt non-blocking cho master_fd
    flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
    fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    env = {
        "TERM": "xterm-256color",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": home_dir,
        "USER": target_username,
        "LOGNAME": target_username,
        "SHELL": "/bin/bash",
        "LANG": "en_US.UTF-8"
    }

    def _setup_child_terminal(fd):
        def _preexec():
            # Tạo process group / session mới và gắn slave PTY làm controlling tty
            os.setsid()
            try:
                import fcntl
                import termios
                fcntl.ioctl(fd, termios.TIOCSCTTY, 0)
            except Exception:
                pass
        return _preexec

    try:
        proc = await asyncio.create_subprocess_exec(
            *shell_cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            cwd=spawn_cwd,
            env=env,
            preexec_fn=_setup_child_terminal(slave_fd),
            close_fds=True
        )
    except Exception as fe:
        os.close(slave_fd)
        os.close(master_fd)
        await websocket.send_text(f"\r\n\x1b[31m[Lỗi] Không thể khởi động Shell cách ly: {str(fe)}\x1b[0m\r\n")
        await websocket.close()
        return

    os.close(slave_fd)

    loop = asyncio.get_running_loop()
    closed = False

    async def pty_reader():
        nonlocal closed
        empty_count = 0
        while not closed:
            try:
                # Đọc output từ PTY
                data = await loop.run_in_executor(None, _read_fd, master_fd)
                if data:
                    await websocket.send_text(data.decode("utf-8", errors="replace"))
                    empty_count = 0
                else:
                    empty_count += 1
                    if proc.returncode is not None and empty_count > 5:
                        break
                    await asyncio.sleep(0.02)
            except Exception:
                break
        closed = True

    reader_task = asyncio.create_task(pty_reader())

    try:
        while not closed and proc.returncode is None:
            msg = await websocket.receive_text()
            # Kiểm tra xem có phải lệnh resize window không: json format {"resize": [cols, rows]}
            if msg.startswith('{"resize":') and msg.endswith('}'):
                try:
                    rdata = json.loads(msg)
                    cols, rows = rdata["resize"]
                    # ioctl set window size
                    winsize = struct.pack("HHHH", rows, cols, 0, 0)
                    fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
                    continue
                except Exception:
                    pass
            
            # Ghi dữ liệu phím bấm của người dùng vào PTY
            os.write(master_fd, msg.encode("utf-8"))
    except (WebSocketDisconnect, asyncio.CancelledError):
        pass
    except Exception:
        pass
    finally:
        closed = True
        reader_task.cancel()
        try:
            os.close(master_fd)
        except Exception:
            pass
        if proc.returncode is None:
            try:
                proc.terminate()
            except Exception:
                pass

def _read_fd(fd: int) -> bytes:
    try:
        r, _, _ = select.select([fd], [], [], 0.05)
        if fd in r:
            return os.read(fd, 4096)
    except Exception:
        return b""
    return b""

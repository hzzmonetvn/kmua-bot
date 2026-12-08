# Architecture Decision Records (ADR) & Design Log

## 2026-11-11: Gửi câu trả lời hoàn chỉnh, mặc định tắt stream
- Chọn `agent_streaming = false` cho cấu hình đang chạy và mặc định source; giữ typing nền để báo tiến trình mà không gửi/edit bản nháp liên tục.
- Nhánh không stream chỉ gửi một lần khi lượt chạy kết thúc; kết quả cuối thay thế lời dẫn trước công cụ, tránh mất câu trả lời cuối. Giữ `deps` khi gửi để bảo toàn định tuyến.
- Không hạ model hoặc reasoning effort: chưa có đo đạc chứng minh đây là nút thắt. Tắt stream giảm thao tác gửi/edit Telegram, không đảm bảo giảm thời gian sinh nội dung từ provider.
- Không xóa nhánh streaming để tránh thay đổi lan rộng; vẫn có thể bật lại bằng cấu hình.
- Kiểm thử: 18 bài kiểm tra complete reply và agent controls chạy thành công.


## 1. Tùy chỉnh Reasoning Effort (Cấu hình toàn cục & Ghi đè cấp chat)
- **Lựa chọn**:
  - Khai báo `app_config.agent_reasoning_effort` (hỗ trợ `low`, `medium`, `high`, `max` hoặc `None`).
  - Lưu trữ ghi đè cấp chat trên `memttlcache` với key `agent_chat_effort_override:{chat_id}` thông qua lệnh Telegram `/effort [@chat_id] [low|medium|high|max|default|reset]`.
  - Truyền `model_settings={"thinking": effective_effort}` vào `agi.iter(...)` của Pydantic AI khi chạy agent trong `runner.py`.
- **Cân nhắc & Loại bỏ**:
  - *Lưu cấu hình effort vào bảng SQL database*: Bị loại bỏ vì các phiên trao đổi và điều chỉnh mô hình/effort thường diễn ra nhanh theo ngữ cảnh tương tác và đồng nhất với cơ chế cache model override hiện tại (`agent_chat_model_override`).
  - *Truyền trực tiếp qua `extra_headers` hoặc tham số riêng của từng provider*: Bị loại bỏ vì Pydantic AI đã chuẩn hóa trường `thinking: ThinkingLevel` trong `ModelSettings` (tự động mapping sang thông số suy nghĩ của các model provider tương ứng).

## 2. Telegram Native Rich Draft Streaming & Thinking Preview
- **Lựa chọn**:
  - Tận dụng phương thức `sendRichMessageDraft` của Telegram Bot API với thẻ chuẩn `<tg-thinking>Thinking...</tg-thinking>` và cờ `can_stop=True` (kích hoạt nút dừng màu xanh trên thanh nhập liệu) kết hợp fallback MTProto `InputSendMessageRichMessageDraftAction` qua `OfficialRichDraftStreamer`.
  - Khởi tạo sớm `StreamingOutput` và gửi bản tin nháp `<tg-thinking>Thinking...</tg-thinking>` ngay khi nhận turn xử lý, trước khi sinh ra token đầu tiên từ mô hình. Điều này kích hoạt widget Thinking native của Telegram kèm icon AI và đồng hồ đếm thời gian thực (0s, 1s, 2s...).
  - Bắt các sự kiện `ThinkingPart` / `ThinkingPartDelta` từ mô hình suy luận để duy trì trạng thái suy nghĩ liên tục trước khi token văn bản đầu tiên xuất hiện.
  - Khi token văn bản streaming bắt đầu trả về, cập nhật nội dung draft gồm khối `<tg-thinking>` và nội dung đang stream. Nếu peer không hỗ trợ draft streaming (ví dụ nhóm Telegram - trả về `TEXTDRAFT_PEER_INVALID`), tự động fallback sang cơ chế `_legacy_preview_started`.
- **Cân nhắc & Loại bỏ**:
  - *Gửi text thuần "Thinking..." thay vì thẻ `<tg-thinking>`*: Bị loại bỏ vì Telegram client sẽ chỉ hiển thị như văn bản gõ nháp bình thường chứ không render thành widget Thinking với đồng hồ bấm giờ (0s) và hiệu ứng xoay.
  - *Chỉ dùng edit message định kỳ*: Bị loại bỏ vì Telegram Bot API áp dụng rate limit chặt chẽ cho edit message (gây trễ và giật lag preview).
  - *Gửi tin nhắn riêng "Thinking..." rồi edit thành câu trả lời*: Bị loại bỏ vì tạo tin nhắn rác không cần thiết nếu agent cần gọi tool hoặc suy nghĩ lâu.

## 3. Dynamic Meta-Tooling cho OmniRoute OpenAPI Spec
- **Lựa chọn**:
  - Xây dựng 2 meta-tools: `search_omniroute_api` (tìm kiếm endpoint theo keyword) và `call_omniroute_api` (thực thi API request theo method, path, query_params, body).
  - Thêm header `User-Agent: Mozilla/5.0` để tương thích với cơ chế WAF/Cloudflare phía trước API.
  - Lấy token quản trị từ cấu hình `app_config.agent_omniroute_token` và tự động gắn header `Authorization: Bearer <token>`.
  - Đăng ký công cụ với điều kiện bảo vệ `prepare_not_guest_mode` và `prepare_omniroute_tools`.
- **Cân nhắc & Loại bỏ**:
  - *Sinh static tool cho toàn bộ 988 endpoints*: Bị loại bỏ vì spec có tới gần 1,000 endpoint, nếu nhồi toàn bộ vào schema công cụ của model sẽ gây tràn context window và tăng chi phí token không cần thiết.

## 4. Tích hợp REA (Reverse Engineer Anything) Skill
- **Lựa chọn**:
  - Nhúng tri thức, quy trình định tuyến mục tiêu và phương pháp luận phân tích dịch ngược từ `Mach1ll/rea` vào `_resolve_instructions` trong `waku/plugins/agent/agent.py`.
  - Phân tầng kỹ thuật rõ ràng theo loại artifact: Native (ELF, PE, Mach-O), Android (APK, DEX), JavaScript/Electron (ASAR, bundles), WebAssembly (WASM/WAT), Firmware và EVM bytecode.
  - Áp dụng nguyên tắc lập luận dựa trên bằng chứng (Evidence-based): tách biệt dữ kiện quan sát trực tiếp (Observations), suy luận (Inferences) và điểm chưa xác định (Unknowns).
- **Cân nhắc & Loại bỏ**:
  - *Cài đặt trực tiếp full REA node runtime/npm package vào container bot*: Bị loại bỏ vì bot chạy trên môi trường Python container nhẹ, không cần thiết phải mang theo toàn bộ disassembler/Node CLI nặng nề làm phình to image. Nhúng quy trình chỉ dẫn (methodology) giúp agent điều phối và phân tích chính xác với công cụ sẵn có.

## 5. Media & File Delivery Tools và Path Traversal Guard
- **Lựa chọn**:
  - Triển khai `waku/plugins/agent/tools/media.py` cung cấp `send_file`, `send_photo`, `send_video` hỗ trợ cả URL Internet và đường dẫn local.
  - Thiết lập cơ chế Path Traversal Guard nghiêm ngặt: chặn đứng mọi truy cập tới các file nhạy cảm (`.env`, `settings.toml`, `*.key`, `id_rsa`, `passwd`, `shadow`, `.git`) và các thư mục hệ thống nguy hiểm (`/etc`, `/proc`, `/sys`, `/root/.ssh`).
  - Gửi kèm trạng thái chat action tương ứng (`UPLOAD_DOCUMENT`, `UPLOAD_PHOTO`, `UPLOAD_VIDEO`) và reply parameters theo tin nhắn gốc.
- **Cân nhắc & Loại bỏ**:
  - *Cho phép đọc bất kỳ đường dẫn nào trên host/container*: Bị loại bỏ vì tiềm ẩn rủi ro bảo mật nghiêm trọng (LFI / Path Traversal có thể làm rò rỉ token bot hoặc API keys).

## 6. Sinh ảnh và video qua OmniRoute API
- **Lựa chọn**:
  - Nâng cấp `generate_image` trong `waku/plugins/agent/tools/image.py` tự động fallback sang OmniRoute `POST /api/v1/images/generations` với model `antigravity/gemini-3.1-flash-image` khi `image_gen_client` chưa cấu hình.
  - Bổ sung `generate_video` gọi `POST /api/v1/videos/generations` (mặc định model `veoaifree-web/veo` hoặc `veo-free/veo`), tự động download video kết quả và gửi trực tiếp qua `send_video` của Telegram.
  - Cập nhật `prepare_image_gen_tools` để kích hoạt công cụ khi `agent_omniroute_api_url` khả dụng.
- **Cân nhắc & Loại bỏ**:
  - *Bắt buộc cấu hình thêm provider riêng trong `settings.toml` cho ảnh*: Bị loại bỏ vì OmniRoute đã cung cấp sẵn endpoint OpenAI-compatible với 4,000+ models, tận dụng trực tiếp token hiện có giúp hệ thống gọn gàng và không cần sửa cấu hình phức tạp.

## 7. Kiểm soát đặc quyền OmniRoute & Bảo mật Hạ tầng api.hzzmonet.io.vn
- **Lựa chọn**:
  - Thiết lập ranh giới đặc quyền nghiêm ngặt (Privilege Boundary / RBAC): Chỉ duy nhất bot owner (@Hzzmonet / Telegram ID `5523842976`) mới có quyền truy cập, hiển thị công cụ (`search_omniroute_api`, `call_omniroute_api`) và thực thi bất kỳ thao tác quản trị nào trên `api.hzzmonet.io.vn`.
  - Bảo vệ 3 lớp (Defense in Depth):
    1. *Schema/Tool Filtering Layer*: `prepare_omniroute_tools` ẩn hoàn toàn công cụ khỏi schema mà LLM nhìn thấy đối với tất cả người dùng không phải là owner `5523842976`.
    2. *Execution Guard Layer*: Cả `search_omniroute_api` và `call_omniroute_api` đều kiểm tra `_is_owner(ctx)` trước khi gửi bất kỳ request mạng nào, từ chối ngay lập tức với `PermissionError` nếu có hành vi gọi trái phép.
    3. *Instruction & Reasoning Guard Layer*: Nhúng `_OMNIROUTE_SECURITY_INSTRUCTIONS` vào system prompt chỉ đạo mô hình từ chối tuyệt đối mọi yêu cầu can thiệp hạ tầng, tắt/bật model (ví dụ "tắt gemini", "đổi key") từ các thành viên khác trong nhóm chat.
  - Tách biệt `generate_video` / `generate_image` với `prepare_video_gen_tools` / `prepare_image_gen_tools`: cho phép người dùng thông thường sinh media nhưng không cho phép can thiệp API quản trị OmniRoute.
- **Cân nhắc & Loại bỏ**:
  - *Chỉ chặn ở tầng prompt*: Bị loại bỏ vì LLM có thể bị jailbreak hoặc nhầm lẫn prompt injection từ tin nhắn của người dùng trong nhóm.
  - *Chỉ chặn ở tầng tool execution*: Bị loại bỏ vì nếu tool vẫn xuất hiện trong tool schema, LLM sẽ cố gắng gọi tool và trả về thông báo lỗi hoặc lộ endpoint. Việc ẩn hoàn toàn ở `prepare` giúp agent không hề biết đến sự tồn tại của công cụ quản trị.

## 8. Nhận diện Định danh Người dùng & Xác thực Quyền Owner trong Ngữ cảnh Nhóm Chat
- **Lựa chọn**:
  - Bổ sung `|发送者ID:{user_id}` vào tất cả các tiền tố nhãn tin nhắn (`[当前消息|...]`, `[群聊消息|...]`, `[被引用的消息|...]`) trong `waku/plugins/agent/prompt.py`.
  - Giúp LLM nhận diện tường minh `user_id` thực tế của người gửi thay vì chỉ dựa vào `sender_name` (tránh hiểu nhầm tên giả mạo hoặc từ chối thực hiện lệnh của Owner khi ở trong nhóm).
- **Cân nhắc & Loại bỏ**:
  - *Chỉ truyền `user_id` qua `ContextInfo`*: Bị loại bỏ vì `ContextInfo` chỉ được sinh ở tin nhắn đầu tiên khi khởi tạo cuộc trò chuyện mới, còn các lượt hội thoại sau (khi history đã có) sẽ không có ContextInfo, dẫn đến bot mất dấu ID người gửi trong các lượt chat tiếp theo.

## 9. Điều phối công cụ, giới hạn lượt và xác nhận restart
- **Lựa chọn**:
  - Đăng ký `send_inline_buttons` như công cụ thực thi gửi Telegram `InlineKeyboardMarkup`, thay vì `ask_user` ở danh sách kiểu output; tái sử dụng `websearch`, lệnh model theo chat và luồng xác nhận restart. Nút không tự cấp quyền. Chỉ ID `5523842976` đã xác thực ở tin nhắn thật hoặc callback hợp lệ được đổi model hay yêu cầu restart qua công cụ.
  - Giới hạn request, số lần gọi công cụ và token trong cả hai nhánh xử lý; thêm cooldown nguyên tử theo chat/người dùng. Không ghi tham số hoặc kết quả công cụ vào log.
  - Restart chỉ được thực hiện sau xác nhận ngắn hạn và khi tiến trình có `WAKU_SUPERVISED_RESTART=1`; Docker Compose khai báo cờ này cùng chính sách khởi động lại. Restart không reload cấu hình hoặc deploy mã mới.
  - Dùng Unicode cho biểu tượng nút; không mô phỏng trạng thái Premium khi chưa có custom-emoji ID và client hỗ trợ.
- **Cân nhắc & Loại bỏ**:
  - *Nút callback chạy lệnh tùy ý từ nội dung chat*: Bị loại bỏ vì callback là dữ liệu không đáng tin, phải xác thực tại điểm thực thi.
  - *Giữ `ask_user` làm output tool duy nhất*: Bị loại bỏ vì model có thể không chọn output đó cho yêu cầu tạo nút và nói rằng chỉ có poll; công cụ gửi nút được đặt trực tiếp trong danh sách tool cùng chỉ dẫn định tuyến rõ ràng.
  - *Thoát tiến trình ở môi trường không có supervisor*: Bị loại bỏ vì bot sẽ ngừng hoạt động thay vì khởi động lại.
  - *Gắn custom emoji chưa cấu hình*: Bị loại bỏ vì không có ID hợp lệ để kiểm chứng.

## 10. Media, URL và quyền truy cập OmniRoute
- **Lựa chọn**:
  - File local chỉ được đọc trong `agent_upload_dir`, mở với `O_NOFOLLOW` và giới hạn dung lượng; URL tải xuống kiểm tra IP công khai ở kết nối và từng redirect, giới hạn dung lượng/thời gian.
  - Chỉ owner đã xác thực được gọi bất kỳ endpoint OmniRoute nào, kể cả sinh ảnh/video; `image_gen_client` độc lập vẫn có thể phục vụ sinh ảnh theo cấu hình. `webfetch` URL tùy ý chỉ hiện cho owner; người dùng khác vẫn có `websearch` và các công cụ gửi media từ nguồn hợp lệ. Chặn URL tải media trỏ trực tiếp tới host API quản trị.
- **Cân nhắc & Loại bỏ**:
  - *Sinh ảnh/video qua token OmniRoute cho mọi thành viên*: Bị loại bỏ vì trái với ranh giới chỉ-owner của `api.hzzmonet.io.vn`; cần dịch vụ sinh media riêng nếu muốn mở cho mọi người.
  - *Blacklist đường dẫn local hoặc chỉ kiểm tra DNS trước khi kết nối*: Bị loại bỏ vì symlink, traversal và DNS rebinding.
  - *Cho mọi người crawl URL tùy ý*: Bị loại bỏ vì trình thu thập web hiện tại chưa khóa URL nội bộ, DNS và redirect.

## 11. Kết nối MCP opt-in
- **Lựa chọn**:
  - Chỉ đăng ký các server HTTPS và tên công cụ được người vận hành cấu hình trước; audience là `owner` (mặc định) hoặc `public`. Kết nối kiểm tra IP công khai tại socket, không theo redirect, có thời hạn và cắt ngắn kết quả. Không cấu hình thì không có công cụ MCP.
- **Cân nhắc & Loại bỏ**:
  - *Nhận endpoint, thông tin xác thực hoặc lệnh `stdio` từ tin nhắn*: Bị loại bỏ vì mở quyền gọi mạng và chạy lệnh ngoài phạm vi cho phép.
  - *Tự chọn server MCP công cộng*: Bị loại bỏ vì chưa có server tin cậy để kiểm chứng.

## 12. Danh tính người gửi do backend xác thực trong chỉ dẫn
- **Lựa chọn**:
  - Mỗi lượt chạy, `_dynamic_instructions` ghép thêm khối `[Verified sender]` từ `sender_identity_instructions(ctx)`, dùng chung `_verified_owner` với các công cụ owner-only. Owner thật được báo rõ là owner; mọi người khác được báo rõ là không phải owner.
- **Cân nhắc & Loại bỏ**:
  - *Để model tự so `发送者ID` với ID trong chỉ dẫn bảo mật*: Bị loại bỏ vì model vẫn bỏ sót và từ chối owner, hoặc dựa vào tên hiển thị.
  - *Đặt danh tính trong nội dung tin nhắn người dùng*: Bị loại bỏ vì nội dung đó có thể bị giả mạo; chỉ dẫn hệ thống do backend sinh ra.

## 13. Tối ưu phòng thủ đa tầng & Chuẩn hóa ranh giới công cụ
- **Lựa chọn**:
  - Chuẩn hóa chuẩn hóa URL hostname với `.rstrip(".").lower()` khi so sánh domain quản trị `api.hzzmonet.io.vn`.
  - Khóa chặt endpoint gọi hạ tầng trong `call_omniroute_api`: chỉ chấp nhận path bắt đầu bằng `/api/` và từ chối tuyệt đối `//` để tránh bypass đường dẫn hoặc chuyển hướng không mong muốn.
  - Sửa đổi cơ chế `UsageLimits` trong `runner.py`: hỗ trợ giá trị `<= 0` đại diện cho không giới hạn (`None` trong Pydantic AI) thay vì ép buộc `max(1, limit)`.

## 14. Khắc phục lỗi bot không phản hồi sau khi thay đổi model chat (/model và change_chat_model)
- **Lựa chọn**:
  - Nhận diện các từ khóa reset (`default`, `reset`, `clear`, `none`) trong lệnh `/model` và công cụ `change_chat_model` để xóa override và đưa model về mặc định toàn bot thay vì gán chuỗi literal `'default'` vào cache (nguyên nhân gây lỗi HTTP 400 Bad Request từ OmniRoute: `Unable to determine provider for model 'default'`).
  - Phân tích linh hoạt target chat ID trong `/model`: chấp nhận cả ID bắt đầu bằng `@` hoặc số nguyên trực tiếp (ví dụ `-100...`) để tránh lỗi gộp chat ID vào tên model khiến provider bị hiểu sai.
  - Kiểm tra và xác thực `provider_name` trước khi lưu override; từ chối và hướng dẫn rõ ràng nếu provider chưa cấu hình trong `agent_providers` (kèm gợi ý prefix `default/<model>` cho các model trên OmniRoute).
  - Bổ sung cơ chế phòng vệ và tự phục hồi (fail-safe recovery) trong `runner.py`, `followup.py` và `provider.py`: tự động phát hiện override hỏng hoặc chuỗi `'default'`, xóa sạch cache sai và fallback an toàn về global default model (`model` / `multimodal_model`) thay vì crash unhandled exception làm bot im lặng.
- **Cân nhắc & Loại bỏ**:
  - *Tự động biến mọi chuỗi model không có provider thành `default/<spec>` trong `_parse_spec`*: Bị loại bỏ vì vi phạm hợp đồng kiến trúc đa provider (`provider/model`), làm mất khả năng phát hiện lỗi nhập sai provider của người dùng và làm sai lệch các test case ranh giới provider.
  - *Chỉ sửa lệnh `/model` mà không thêm fallback trong `runner.py`*: Bị loại bỏ vì các chat đã bị dính override hỏng trước đó trong bộ nhớ cache vẫn sẽ tiếp tục làm bot im lặng cho đến khi can thiệp thủ công.
- **Cân nhắc & Loại bỏ**:
  - *Cho phép đường dẫn tùy ý trong `call_omniroute_api`*: Bị loại bỏ vì API đặc quyền của OmniRoute chỉ phục vụ các endpoint `/api/...`, việc mở rộng tùy ý làm tăng rủi ro truy cập ngoài dự kiến.
  - *Giữ nguyên `max(1, limit)` cho mọi trường hợp*: Bị loại bỏ vì khi người vận hành cấu hình `0` (với ý định tắt giới hạn), hệ thống sẽ ngắt lượt ngay token đầu tiên.

## 14. Tối ưu độ trễ Agent & Chuyển đổi API sang Localhost
- **Lựa chọn**:
  - Trỏ base URL của LLM provider `default` sang `http://localhost:20128/v1` và OmniRoute sang `http://localhost:20128` trong `settings.toml`.
  - Loại bỏ các khoảng `asyncio.sleep` giả lập độ trễ gõ phím ngẫu nhiên trong `waku/plugins/agent/output.py:reply_output` khi gửi các đoạn tin nhắn fallback, cho phép tin nhắn xuất hiện ngay lập tức trên Telegram sau khi sinh xong.
  - Hạ `agent_context_window_tokens` từ 400,000 xuống 32,000 tokens và `agent_context_compress_ratio` xuống 0.8 để kích hoạt cơ chế nén lịch sử tự động, ngăn chặn bùng nổ kích thước context và giảm TTFT (Time To First Token).
  - Đặt `agent_reasoning_effort = "low"` thay cho `"medium"` để giảm thời gian mô hình dành cho reasoning token trước khi trả lời.
- **Cân nhắc & Loại bỏ**:
  - *Giữ độ trễ gõ phím giả lập*: Bị loại bỏ vì gây hoãn thêm từ 5–15 giây cho mỗi lượt trả lời 3-5 đoạn tin nhắn, làm trải nghiệm phản hồi rất chậm.
  - *Tắt hoàn toàn streaming*: Bị loại bỏ vì streaming draft vẫn cung cấp phản xạ ban đầu tốt khi Telegram client hỗ trợ.

## 17. Khắc phục lỗi Streaming Preview, Deprecation Warnings và Đồng bộ Môi trường Zalo Bot
- **Lựa chọn**:
  - Bắt lỗi và không re-raise trong `_send_new_message` (`waku/plugins/agent/output.py`): kiểm tra `preview_text = plain[: self.MAX_PREVIEW_LENGTH]` và `if not preview_text.strip(): return False` để phòng ngừa triệt để lỗi `400 MESSAGE_EMPTY`. Khi `reply_text` ném ngoại lệ (như `ChatWriteForbidden` hoặc ngắt kết nối mạng), ghi log warning và trả về `False` thay vì ném exception làm crash `_start_task`.
  - Trong `finalize()` của `StreamingOutput`: bọc `await self._start_task` trong `try...except` để đảm bảo quá trình hoàn tất tin nhắn và fallback về `reply_output` luôn diễn ra ổn định, ngay cả khi preview ban đầu không gửi được.
  - Trong `waku/plugins/agent/rich_output.py`: kiểm tra `pyrogram.errors.Forbidden` để re-raise trực tiếp thay vì cố gắng gửi lại tin nhắn plain text khi bot không có quyền gửi tin nhắn trong chat (`ChatWriteForbidden`).
  - Thay thế toàn bộ tham số deprecated `retries` bằng `tool_retries` và `output_retries` theo chuẩn Pydantic AI trên các file `waku/plugins/agent/agent.py`, `waku/plugins/agent/followup.py` và `waku/plugins/agent/sticker_memory.py`.
  - Khắc phục cờ đăng nhập trong `waku/zalobot/zlapi/Async/_state.py`: thiết lập `cls._loggedin = True` khi lấy thành công secret key `zpw_enk` từ Zalo Web API.
  - Đồng bộ các gói phụ thuộc `pycryptodome` và `munch` vào môi trường ảo `.venv` bên trong container `waku-bot`, đồng thời bổ sung volume mount `pyproject.toml` và `uv.lock` trong `docker-compose.yml` để đảm bảo bot luôn đủ module khi khởi động lại.
- **Cân nhắc & Loại bỏ**:
  - *Để `_send_new_message` tiếp tục re-raise ngoại lệ*: Bị loại bỏ vì streaming preview chỉ là tính năng phụ trợ hiển thị; nếu gửi tin nhắn nháp thất bại không được phép làm hủy bỏ hoặc ngắt quãng cả phiên trả lời của agent.
  - *Chỉ sửa mã nguồn trên host mà không cập nhật venv/mount file vào container*: Bị loại bỏ vì container `waku-bot` chạy độc lập với venv riêng; nếu không cài đặt thư viện vào container thì Zalo bot sẽ gặp lỗi `ModuleNotFoundError: No module named 'Crypto'`.






## 2026-11-21: Sandbox exec, thay OmniRoute bằng 9router, hiển thị full lỗi

### 1. Hiển thị đầy đủ lỗi thay vì câu chung chung
- **Lựa chọn**: thêm `_format_agent_error_detail()` trong `runner.py`, render `Class: message`, đi kèm chuỗi `__cause__`/`__context__`, escape HTML và cắt ở 3500 ký tự. Nhánh `except Exception` không còn nuốt lỗi; nhánh `ModelHTTPError` không còn che `body`.
- **Phạm vi**: chi tiết chỉ hiện khi `user_id in app_config.owners`. Lỗi provider thường chứa endpoint, key prefix và nội dung upstream — không được để lộ trong group chat.
- **Cân nhắc & Loại bỏ**:
  - *Hiện full lỗi cho mọi người*: loại bỏ vì rò rỉ credential và cấu hình nội bộ ra nhóm công khai.
  - *Chỉ ghi log, giữ câu thân thiện*: loại bỏ vì đây chính là vấn đề cần sửa — owner không debug được từ chat.
  - *Thêm nhánh bắt `TimeoutError` riêng*: loại bỏ, `run_agent()` đã bắt `TimeoutError` và trả thông báo có số giây; thêm nữa là code chết.

### 2. 9router thay OmniRoute
- **Lựa chọn**: module mới `tools/nine_router.py` với `nine_router_status`, `nine_router_models`, `nine_router_chat`. Xoá `tools/omniroute.py`. Sinh ảnh/video chuyển sang `/v1/images/generations` và `/v1/videos/generations` của 9router.
- **Lý do**: 9router **không có** `/api/openapi/spec` (endpoint duy nhất mà 2 meta-tool cũ dựa vào). Nó có `/api/health` và `/v1/models[?kind]`.
- **Cân nhắc & Loại bỏ**:
  - *Giữ meta-tool "search spec"*: loại bỏ vì spec không tồn tại; tool sẽ luôn trả "No OpenAPI spec loaded".
  - *Sinh static tool cho toàn bộ 4380 model*: loại bỏ vì tràn context; `nine_router_models` lọc theo `query` thay thế.
  - *Đổi tên biến config cũ ngay*: giữ `agent_omniroute_api_url/token` để `settings.toml` hiện có không vỡ, nhưng không còn code nào đọc chúng.

### 3. `keep_spec_as_model` cho provider gateway
- **Vấn đề**: `_parse_spec("cx/codex-auto-review")` trả model `codex-auto-review`. Gateway 9router cần nguyên id `cx/codex-auto-review`. Đã test: bản trần trả `model_not_found` / lỗi quota sai provider.
- **Lựa chọn**: thêm `ProviderConfig.keep_spec_as_model`; khi bật, model id gửi đi là nguyên spec.
- **Cân nhắc & Loại bỏ**:
  - *Đổi `_parse_spec` để giữ prefix*: loại bỏ vì phá mọi provider khác đang dùng `provider/model`.
  - *Thêm `model_prefix` cấu hình được*: loại bỏ vì `keep_spec_as_model` là đủ; thêm nữa là cấu hình thừa.

### 4. `sandbox_exec` — shell trên VPS riêng, owner-only
- **Lựa chọn**:
  - `tools/sandbox_session.py` giữ **một shell bền mỗi chat** qua `asyncssh`, không PTY (có PTY thì shell echo lại lệnh). `cd` và `export` tồn tại giữa các lần gọi.
  - Mỗi lệnh kết thúc bằng marker riêng mang `exit code` và `$PWD`; session tự đồng bộ cwd.
  - `tools/sandbox.py` là tầng policy: `classify()` trả `block` / `confirm` / `allow`.
  - `block`: `rm -rf /`, `mkfs`, `dd of=/dev/*`, fork bomb, `shutdown`/`reboot`, `curl|sh`, `chmod -R 777 /`, ghi `/etc/passwd|shadow|sudoers`, `history -c`.
  - `confirm`: `rm`, cài/gỡ gói, `systemctl`, `docker`, tài khoản, `crontab`, firewall, `mount`, `git push --force`, `kill`, `truncate`.
  - Lệnh `confirm` gửi nút ✅/❌ cho owner, TTL 300s, token dùng một lần; xác nhận lại kiểm tra owner từ `app_config.owners`.
- **Cân nhắc & Loại bỏ**:
  - *Chạy lệnh trong subshell để `exit` không giết session*: loại bỏ vì `cd`/`export` mất — trái yêu cầu session bền. Thay bằng bắt `_ShellClosed`, reset session, lần sau tự mở lại.
  - *Chỉ dựa vào prompt để chặn lệnh nguy hiểm*: loại bỏ vì nội dung group chat có thể inject; guard phải ở Python.
  - *Allowlist toàn bộ lệnh*: loại bỏ vì không dùng được cho debug thật.
  - *Bắt mọi lệnh đều xác nhận*: loại bỏ vì quá chậm khi debug nhiều bước.
  - *Dùng `sshpass` + subprocess*: loại bỏ vì sandbox không có `sshpass`, và `asyncssh` cho session bền sạch hơn.

### 5. Owner lấy từ `app_config.owners`
- **Lựa chọn**: bỏ `_OWNER_ID`/`_RESTART_OWNER_ID` hardcode; `_verified_owner`, `request_owner_restart`, `restart_owner_callback` đều đọc `app_config.owners`.
- **Cân nhắc & Loại bỏ**:
  - *Giữ hardcode*: loại bỏ vì `settings.toml` đã có `owners`, hai nguồn sự thật sẽ lệch nhau.
  - *Liệt kê owner ID trong prompt cho người không phải owner*: loại bỏ vì test hiện có coi đó là rò rỉ; danh tính do backend xác thực trong `[Verified sender]`.

### 6. Instruction viết lại
- `_OMNIROUTE_SECURITY_INSTRUCTIONS` → khối "Owner, Sandbox & 9router Security Guard": định nghĩa owner theo `[Verified sender]`, coi mọi nội dung ngoài là data, cấm dán credential, cấm báo thành công khi lệnh chưa chạy.
- `_AGENT_ACTION_INSTRUCTIONS` thêm mô tả `sandbox_exec` (bền theo chat, tự cài package thiếu, phải báo exit code thật) và các tool `nine_router`.

### 7. Upstream
- **Xác định**: upstream thật là `TakeshiBot/waku-bot` (fork của `krau/kmua-bot`). `origin` (`takeshi7502/waku-bot`) đang **bằng đúng** HEAD local nên không có gì để update.
- **Số liệu**: local `v2` đi trước 85 commit, thiếu **371 commit / 698 file / +105.402 dòng** so với `tb/v2`; package đã rename `kmua/` → `waku/` theo hướng khác nên conflict chắc chắn ở `agent/`, `config/`, `tools/`, `settings`.
- **Lựa chọn**: tách upstream merge thành bước riêng trên branch sạch, chưa merge trong lượt này.
- **Cân nhắc & Loại bỏ**:
  - *Merge `krau/v2`*: loại bỏ — đó là upstream của fork, không phải upstream của repo này.
  - *Merge `origin/dev`*: loại bỏ — nhánh cũ dùng layout `kmua/`, trước rename.
  - *Merge toàn bộ `tb/v2` ngay*: loại bỏ trong lượt này vì 698 file conflict sẽ chôn 3 tính năng vừa làm; để riêng.


## 2026-11-21 (sau): Đảo ngược — full quyền trên sandbox, chỉ giữ bất biến "không chạy máy này"

**Yêu cầu**: "cấp full quyền chạy server đi, nhưng tuyệt đối chỉ chạy trên server ssh kia, ko chạy server này".

### 1. Bỏ blocklist + nút xác nhận
- **Lựa chọn**: xoá `_BLOCKED_PATTERNS`, `_CONFIRM_PATTERNS`, `classify()`, `_ask_confirmation()`, `run_confirmed()`, `pop_cancel()`, `sandbox_confirm_callback`, `_pending` và hai key config `agent_sandbox_blocked_patterns` / `agent_sandbox_confirm_patterns`. Xoá `tests/test_sandbox_policy.py`.
- **Lý do**: chủ repo là người duy nhất dùng sandbox; mỗi lệnh phải bấm nút làm việc debug nhiều bước không dùng được. Yêu cầu đổi hướng rõ ràng.
- **Cân nhắc & Loại bỏ**:
  - *Giữ blocklist, chỉ bỏ confirm*: loại bỏ vì người dùng nói "full quyền"; giữ nửa vời thì `rm -rf /` vẫn bị chặn mà `systemctl` lại không.
  - *Giữ confirm cho lệnh "cực nguy hiểm"*: loại bỏ vì không có tiêu chí khách quan, và chính là thứ vừa được yêu cầu bỏ.
  - *Xoá luôn kiểm tra owner*: loại bỏ — "full quyền" nói về phạm vi lệnh, không phải về người được chạy.

### 2. "Không chạy server này" thành kiểm tra kỹ thuật, không phải lời hứa
- **Vấn đề**: bỏ hết guard thì bất biến duy nhất còn lại là "chỉ chạy trên VPS kia". Nếu `agent_sandbox_host` bị đặt thành `localhost`, IP LAN của chính máy, hay một alias trỏ về nó, mọi lệnh sẽ **âm thầm chạy cục bộ** — đúng thứ bị cấm.
- **Lựa chọn**: `assert_remote_host()` trong `sandbox_session._connect_kwargs()`, chạy **trước khi mở kết nối**. Phân giải host; từ chối nếu mọi/không địa chỉ nào là loopback, link-local, unspecified, hoặc trùng địa chỉ của máy này (lấy từ UDP-connect ra ngoài + `getaddrinfo(hostname)`). Fail closed: không phân giải được cũng từ chối. Lỗi mới `LocalTargetRefused(SandboxUnavailable)`.
- **Verify thật**: `localhost` → từ chối (`::1`), `10.0.0.174` (IP LAN của máy) → từ chối, `th-bkk05.altare.global` → chạy full quyền (`rm -rf`, `systemctl`, cài gói, `cd` bền).
- **Cân nhắc & Loại bỏ**:
  - *So sánh `/etc/machine-id` hai bên*: loại bỏ — sandbox là container Arch **không có** `machine-id` lẫn `hostname` (đã kiểm tra), nên không dùng được.
  - *So sánh `boot_id`*: loại bỏ — đổi mỗi lần reboot, không ổn định.
  - *Chỉ chặn `localhost`/`127.0.0.1`*: loại bỏ — bỏ lọt IP LAN và alias trỏ về máy, đúng kịch bản nguy hiểm nhất.
  - *Kiểm tra sau khi kết nối rồi mới chạy*: loại bỏ — đã kết nối nghĩa là đã chạm máy; phải chặn trước.

### 3. Instruction cập nhật theo
- `_AGENT_ACTION_INSTRUCTIONS` và `_OMNIROUTE_SECURITY_INSTRUCTIONS` bỏ mọi câu về "chờ xác nhận"; nói rõ owner có full quyền trên sandbox, và lý do bị từ chối chỉ còn: không phải owner, hoặc host trỏ về chính máy bot.


## 2026-11-27: hypervm.sh thay sandbox riêng, đọc file qua VM, log timeout đầy đủ

### 1. Đổi transport sang hypervm.sh, bỏ "session bền"
- **Phát hiện**: `ssh new@hypervm.sh` boot một Firecracker microVM **mới mỗi lần kết nối**, VM chết khi kết nối đóng. Đã kiểm chứng: hai lần đăng nhập liên tiếp có `boot_id` khác nhau và file tạo ở lần trước không còn.
- **Ràng buộc của nền tảng** (từ `skills@hypervm.sh:hyper/SKILL.md`): VM sống tối đa 10 phút, 1 core / 512 MB / 8 GB; **một VM mỗi network tại một thời điểm**; không có gì tồn tại giữa hai lần gọi.
- **Lựa chọn**: `sandbox_session.run_script()` mở một kết nối, pipe script qua `stdin` vào `sh -s`, đọc `stdout`+`stderr`, đóng kết nối. `asyncio.Lock` toàn cục tuần tự hoá các lần gọi vì nền tảng không cho chạy song song. Timeout bị kẹp về `_VM_MAX_SECONDS = 600`.
- **Cân nhắc & Loại bỏ**:
  - *Giữ mô hình session bền*: **không thể** — VM không tồn tại sau khi kết nối đóng. Đây là ràng buộc của dịch vụ, không phải lựa chọn thiết kế.
  - *Mở nhiều kết nối song song cho nhanh*: loại bỏ — đã test, kết nối thứ hai bị `PermissionDenied` khi kết nối thứ nhất còn mở.
  - *Giữ `sandbox_session_reset`*: loại bỏ — mỗi lệnh đã là VM mới, reset vô nghĩa.
  - *Giữ `agent_sandbox_workdir`*: loại bỏ — không có thư mục làm việc nào tồn tại giữa các lần gọi.
  - *Bắt lỗi auth chung chung*: loại bỏ — hypervm.sh in lý do từ chối trước `Permission denied`; `_explain_refusal()` trích dòng đó ra (build toolchain, network đã có VM).

### 2. Tool đọc file: `read_file_via_vm`
- **Vấn đề**: Telegram chỉ cho bytes. PDF, .docx, archive, SQLite, media không trả lời được từ bytes, và không nên giải nén/parse file lạ trên chính máy chạy bot.
- **Lựa chọn**: tải file từ Telegram → base64 → ghi vào `/tmp/upload/` trong VM → cài đúng công cụ cần (`pdftotext`, `pandoc`, `antiword`, `sqlite3`, `ffprobe`, `p7zip`, `unrar`, `exiftool`) → trích text → trả về. `_classify()` chọn chiến lược theo tên file + MIME; nhánh `text` đọc thẳng, `archive` liệt kê rồi trích text của từng file bên trong, `binary` fallback sang `strings`.
- **Giới hạn**: 64 MB mỗi file, output cắt theo `agent_sandbox_output_max_chars`.
- **Cân nhắc & Loại bỏ**:
  - *Chỉ mở rộng danh sách đuôi file trong `prompt.py`*: loại bỏ — vẫn phải parse PDF/Office trên máy bot, và mỗi định dạng mới là một dependency mới vào image.
  - *Dùng API cloud để OCR/parse*: loại bỏ — gửi file người dùng lên dịch vụ ngoài, và cần key.
  - *Cài sẵn mọi công cụ vào image*: loại bỏ — image đã 4.45 GB; VM cài theo nhu cầu, mỗi lần ~5-10s.
  - *Stream file theo chunk*: để dành; base64 một lần đủ cho giới hạn 64 MB và đơn giản hơn.

### 3. Thông báo "Đang khởi tạo VM, vui lòng chờ..."
- **Lý do**: mỗi lần gọi boot VM mất 3-11s, cộng thêm `apt-get install` khi cần công cụ. Không có thông báo thì người dùng thấy bot im lặng.
- **Lựa chọn**: `sandbox_exec` và `read_file_via_vm` gửi `🖥️ Đang khởi tạo VM, vui lòng chờ...` vào chat **trước** khi kết nối; lỗi gửi thông báo không làm hỏng lượt chạy (chỉ log debug). Instruction dặn model **không** lặp lại thông báo này.
- **Cân nhắc & Loại bỏ**:
  - *Sửa tin nhắn thông báo thành kết quả sau khi xong*: loại bỏ — output có thể vượt giới hạn sửa tin của Telegram; giữ thông báo riêng và trả kết quả riêng.
  - *Chỉ dựa vào typing indicator*: loại bỏ — typing không nói được là đang boot máy mới.

### 4. Log timeout đầy đủ thay câu chung
- **Vấn đề**: `bot.msg.agent.errors.timeout` chỉ nói "mất quá nhiều thời gian (180 giây)", không cho biết chết ở đâu. Log thật cho thấy nguyên nhân thực là history ~50k token bị nén lại mỗi lượt, cộng sandbox session liên tục stale.
- **Lựa chọn**: `_TurnTrace` ghi model, bước hiện tại, số request model, số tool call, tool đang chạy, kích thước history. Khi timeout, owner nhận thêm khối `<pre>` chứa các dòng đó; log cũng ghi kèm.
- **Cân nhắc & Loại bỏ**:
  - *Chỉ tăng timeout*: loại bỏ — 180s đã dài; nguyên nhân là nén history lặp lại, tăng timeout chỉ làm chậm phản hồi lỗi.
  - *Hiện trace cho mọi người*: loại bỏ — lộ tên model và cấu trúc nội bộ trong group.


## 2026-11-27: Giữ VM lâu hơn, thêm server dự phòng

### Bối cảnh đo được, không phải suy đoán
Yêu cầu: giữ VM sống 60 phút tính từ lần dùng cuối, config được qua cài đặt/lệnh/agent.

Tôi dựng một script giữ một shell SSH mở trên hypervm.sh và ping mỗi 30s:

```
t=607s alive: PING_606
t=638s DIED TimeoutError
```

VM bị nền tảng giết ở ~638s. Đây là giới hạn cứng của hypervm.sh, không phải thiếu cấu hình. Vì vậy **không có cách nào** giữ VM hypervm 60 phút — hứa hẹn điều đó sẽ là nói dối.

### Quyết định
Hai backend, thử theo thứ tự:
1. **hypervm.sh** (chính): one-shot như cũ, đúng bản chất dịch vụ.
2. **Server dự phòng** (tuỳ chọn, `agent_sandbox_fallback_host`): máy thật, giữ **một shell thường trực** giữa các lần gọi, đóng sau `agent_sandbox_idle_minutes` (mặc định 60) tính từ lần dùng cuối.

`run_script` thử chính trước; nếu chính ném `VmBusy`/`SandboxUnavailable`/`TimeoutError`/`OSError` và có fallback thì chạy trên fallback. **`LocalTargetRefused` không bao giờ fallback** — đó là guard an toàn, không phải lỗi tạm thời.

### Cân nhắc & Loại bỏ
- *Tăng timeout hypervm lên 60 phút*: **không thể** — đã đo, VM chết ở 638s bất kể kết nối còn mở.
- *Mở lại VM hypervm định kỳ và giả lập "session"*: loại bỏ — mỗi VM mới là máy mới, state mất; "giữ VM sống" sẽ thành lời nói dối. Muốn state thì phải có máy thật.
- *Chỉ dùng server cũ, bỏ hypervm*: loại bỏ — hypervm là sandbox cách ly, dùng cho việc không tin cậy; server cũ là máy thật của owner.
- *Lưu cấu hình giữ shell vào DB*: loại bỏ — đây là thiết lập vận hành, `settings.toml` là nguồn; `/sandbox` override runtime chỉ sống tới restart, đủ cho "ra lệnh cho bot".
- *Fallback im lặng*: loại bỏ — câu trả lời ghi rõ backend nào đã chạy, để owner biết lệnh chạy trên máy nào.
- *Dùng `exit` để lấy mã lỗi trong test*: loại bỏ sau khi thử — `exit` giết luôn shell thường trực; code báo lỗi rõ và lần sau tự mở shell mới (đã có test). Test dùng subshell `(exit 7)`.

### Bảo mật
Guard `assert_remote_host` áp cho **cả hai** backend. Kiểm chứng live: `127.0.0.2` và `hypervm.invalid` đều bị từ chối trước khi kết nối.


## 2026-12-01: Kỷ luật làm việc, thông báo khi dùng tool, tài khoản GitHub riêng

### 1. Tách "cách nói" khỏi "cách làm"
- **Vấn đề**: `agent_prompt` của sv29 chỉ định nghĩa tính cách; không có phần nào về việc phải tìm kiếm, phải đọc file, hay phải làm hết việc. Model lười là do **thiếu chỉ dẫn**, không phải do thiếu năng lực.
- **Lựa chọn**: thêm khối `_WORK_DISCIPLINE_INSTRUCTIONS` độc lập, chèn **trước** các khối security/action. Nội dung: bắt buộc `websearch` với dữ kiện không chắc chắn, bắt buộc `read_file_via_vm` với file, cấm dừng giữa chừng rồi bảo user tự làm, cấm bịa URL/output.
- **Cân nhắc & Loại bỏ**:
  - *Sửa thẳng `agent_prompt` trong settings.toml*: loại bỏ — file đó là cấu hình per-deployment, và trộn tính cách với kỷ luật làm việc khiến hai thứ không thể sửa độc lập.
  - *Nhồi vào `_AGENT_ACTION_INSTRUCTIONS`*: loại bỏ — khối đó liệt kê tool, không phải tiêu chuẩn làm việc; trộn vào thì khó đọc và dễ mất khi ai đó sửa danh sách tool.

### 2. Thông báo trạng thái khi dùng tool
- **Vấn đề**: VM boot + `apt-get install` mất 4-11 giây, tìm kiếm vài giây, tạo ảnh hàng chục giây. Chat im lặng không phân biệt được với treo.
- **Lựa chọn**: `StatusReportingToolset` kế thừa `WrapperToolset`, ghi đè `call_tool` để phát `notify_tool_start`/`notify_tool_end`. Đây đúng là pattern thư viện khuyến nghị cho cross-cutting toolset behavior. Một tin nhắn **có thể sửa** mỗi lượt (`status_message_id` trên deps), sửa tối đa 2.5s/lần vì Telegram chặn sửa nhanh, xoá khi lượt kết thúc.
- **Phạm vi**: bọc toàn bộ 56 tool nên không tool nào cần biết mình đang được báo cáo; không trùng lặp với logging sẵn có trong `runner`.
- **Cân nhắc & Loại bỏ**:
  - *Gắn thông báo riêng trong từng tool* (`sandbox.py`, `file_reader.py` đang làm): loại bỏ — lặp code và bỏ sót tool mới. Đã gỡ thông báo trùng trong `sandbox.py`.
  - *Gửi tin nhắn mới cho mỗi tool*: loại bỏ — chat bị spam; sửa một tin giữ mạch hội thoại.
  - *Sửa tin thông báo thành kết quả cuối*: loại bỏ — output có thể vượt giới hạn sửa tin Telegram.
  - *Bọc toàn bộ `tools=[...]`*: **không khả thi** — `Agent(tools=...)` dựng toolset nội bộ không bọc được từ ngoài, nên phải chuyển sang `FunctionToolset([...])` + `toolsets=[...]`.

### 3. GitHub: tài khoản riêng cho bot
- **Lựa chọn**: 6 tool owner-only (`github_whoami`, `github_list_repos`, `github_read_file`, `github_search_code`, `github_list_issues`, `github_create_issue`) gọi REST API bằng `agent_github_token`. `prepare_github_tools` ẩn toàn bộ tool khi token trống, nên bot chưa cấu hình **không thể** vô tình hành động dưới danh nghĩa ai.
- **Lý do tách tài khoản**: dùng token cá nhân của operator nghĩa là một prompt injection thành công có quyền ghi lên mọi repo cá nhân. Tài khoản riêng + fine-grained token giới hạn thiệt hại trong các repo của bot.
- **Cân nhắc & Loại bỏ**:
  - *Dùng chung token với 9router/operator*: loại bỏ — mức quyền quá rộng, không thu hồi được riêng.
  - *Dùng GitHub App thay token*: để dành; token fine-grained đơn giản hơn và đủ cho nhu cầu hiện tại.
  - *Cho mọi user dùng*: loại bỏ — ghi vào repo là hành động có thể phá hoại; giữ owner-only như sandbox.
  - *Chỉ trả mã lỗi HTTP*: loại bỏ — trả nguyên body của GitHub để đọc được lý do (thiếu scope, repo private...).

### 4. `websearch` đã có sẵn, không thêm mới
- Phát hiện `DuckDuckGoSearchTool(DDGS())` đã đăng ký tên `websearch` và `agent_extra_tools` mặc định gồm `["websearch", "webfetch"]`. Tôi đã định thêm tool mới nhưng **gỡ bỏ** để tránh trùng tên.
- **Cân nhắc & Loại bỏ**: *giữ tool tự viết*: loại bỏ — trùng tên `websearch`, và bản có sẵn đã dùng `anyio.to_thread` đúng cách.

## Instabox làm sandbox chính và nhận diện tài khoản GitHub mỗi lượt

- **SSH:** Chọn Instabox qua cấu hình riêng. Xác minh host key bằng fingerprint đã ghim trước khi xác thực bằng token; không dùng mật khẩu, SSH key cá nhân hay agent forwarding. Không thử lại trên máy khác nếu Instabox lỗi. Giữ đường hypervm.sh cũ cho cấu hình khác, không dùng làm fallback cho Instabox.
- **Trạng thái VM:** Mỗi lượt SSH có shell mới nhưng hệ thống tệp có thể tồn tại. Đọc tệp trong thư mục tạm riêng, dọn sau khi xử lý. Không dùng lại đường dẫn cố định từ tên tệp người gửi.
- **GitHub:** Đưa login cấu hình vào hướng dẫn của owner mỗi lượt, dùng `github_whoami` để xác nhận danh tính thật khi cần. Không dựa vào bộ nhớ chat, không gửi token trong hướng dẫn, và không dùng thông tin đăng nhập GitHub trên VM.

## Lượt Instabox dài và nút dừng

- **Giới hạn thời gian:** Dùng `agent_run_timeout = 0` để không cắt lượt Telegram của owner đã xác minh, và `agent_sandbox_timeout = 0` để không cắt lệnh đang chạy trên Instabox. Giữ timeout kết nối SSH và giới hạn lượt của người dùng thường. Chỉ tăng mốc 180 giây không giải quyết được việc lệnh SSH vẫn có deadline riêng.
- **Hủy:** Dùng nút trên tin tiến độ hiện có, gắn mã ngẫu nhiên với đúng người gửi, chat và tác vụ. Hủy task riêng để chạy phần dọn dẹp mà không hủy handler Telegram. Khi SSH đang chạy, gửi TERM rồi thử KILL nếu phiên chưa đóng. Không báo rằng tiến trình đã tách khỏi SSH chắc chắn dừng.

### Cập nhật: cùng giới hạn thời gian cho mọi người dùng Telegram

- `agent_run_timeout = 0` tắt deadline toàn lượt cho cả Telegram thường và Telegram Business. Giá trị dương vẫn có tác dụng nếu người vận hành bật lại. Bỏ mốc 180 giây ngầm thay vì tăng mốc riêng cho owner.
- Deadline không phải phân quyền: giữ nguyên quyền gọi SSH/GitHub và chỉ cho người gửi hủy tác vụ của chính họ. Không đổi giới hạn riêng của kết nối hay dịch vụ bên ngoài.

## 2026-12-03: Chuyển backend sang Go, giữ dữ liệu hiện có

- **Phạm vi:** Telegram/Business, Discord, Zalo, agent, kho sticker, tác vụ nền và API Mini App; giữ frontend. Chỉ thay bot Python sau khi kiểm thử đạt mức tương thích và có đường quay lại.
- **Lát cắt đầu:** Module Go riêng để build/test mà không đổi Compose hay khởi động thêm bot. `waku-preflight` chỉ kiểm tra schema PostgreSQL, đếm tác vụ APScheduler và metadata sticker theo chế độ chỉ đọc. Đầu tiên tương thích HMAC initData và JWT HS256; giữ vai trò ngoài JWT để backend vẫn kiểm tra quyền theo dữ liệu hiện hành. Client model text giữ nguyên cách định tuyến `provider/model`, không theo HTTP redirect, và nhận hủy qua context.
- **Không chọn:** Không dựng vỏ Go chạy lại Python, không tạo schema mới rồi bỏ dữ liệu cũ, không chuyển Bot API thuần túy nếu chưa thay thế được các hành vi MTProto. Không chạy lại job hoặc nạp pickle từ DB trong chương trình Go; phải chuyển sang kiểu dữ liệu rõ ràng và đối chiếu hành vi trước cutover.
- **Mini App thử cục bộ:** `waku-panel-preview` chỉ nghe loopback. Mặc định chỉ đọc `/api/me` và `/api/me/chats`; cờ `-write-test-accounts` bật thêm đăng nhập, chỉnh hai tùy chọn hồ sơ, và đọc/xóa quote cá nhân trên DB thử riêng. Dùng JWT tương thích, không lấy ID từ body/query. Không ghi đè toàn bộ JSON hồ sơ: sửa đúng trường bằng SQL; xóa quote theo đồng thời link và ID trong phiên.
- **Telegram thử cục bộ:** Thêm preview text qua Bot API cho `/chat` và Business, kiểm thử bằng HTTP giả lập, không dùng bot thật. Nút dừng dùng mã riêng theo lượt và chỉ hủy context của người yêu cầu trong đúng chat. Business yêu cầu bật riêng và kiểm tra `can_reply` trước khi gọi model lẫn trước khi gửi. Không dùng preview làm runtime production; Bot API preview chưa có các hành vi MTProto và tool của bản Python.
- **Điều kiện còn lại:** Kiểm thử các transport và API theo contract, đối chiếu truy vấn vector `sqlite-vec`, tập dượt sao lưu/khôi phục và lịch chạy tác vụ trên bản sao. Không mở hai runtime nhận Telegram update bằng cùng token trong lúc chuyển đổi.

## 2026-12-08: Kho skill, bộ nhớ nhóm và token cho bot Go

- **Skill:** Owner và danh sách duyệt được nhập/gỡ Markdown; ghim theo commit và lưu vào kho toàn bot. Không clone hay chạy installer, không cài trên VM và không xem tài liệu là nguồn cấp quyền. Chọn tham chiếu văn bản thay vì plugin thực thi, nên Agent-Reach chưa có các tích hợp phụ thuộc.
- **Handoff:** Chỉ các nhóm owner bật góp/đọc bộ nhớ chung. Giữ tin mới ở cuối prompt, ưu tiên nhóm hiện tại hơn bản tóm tắt chung. Không lưu riêng theo user và không nhập DM/Business. Nén khi bot rảnh, giữ nguyên lịch sử nếu model lỗi hoặc lượt mới hủy nén. Chia sẻ bản tóm tắt thay vì toàn văn; đây không phải cơ chế bảo đảm xóa dữ liệu nhạy cảm.
- **Token:** Dùng usage thật từ cả hai API model khi có; đánh dấu `~` cho ước tính. Không lưu footer vào lịch sử và không cộng chi phí tác vụ nén nền vào lượt trả lời độc lập.
- **Sticker:** Preview Go đọc/ghi đúng schema `stickers` + `sticker_embeddings` cũ qua `sqlite-vec` native, chỉ trên bản sao DB và thư viện do operator chọn. Kiểm tra chiều vector lúc mở, không tạo/migrate DB. Sticker đã học chỉ cập nhật `file_id`/`last_seen`; sticker mới tĩnh được mô tả bằng model vision và nhúng bằng model embedding cũ. `/sticker` chỉ tìm trong nhóm hiện tại. Không port retention eviction, sticker động/video hay gửi tự động trong lượt.
- **Sandbox:** Preview chỉ cho owner chạy `/run` qua SSH, ghim host key SHA256 trước khi gửi lệnh; Instabox dùng token làm username, không gửi key. Tuần tự hoá vì nền tảng chỉ cho một VM mỗi network; timeout tối đa 10 phút; output giới hạn. Không mở tool cho model tự chọn.
- **Kích hoạt chat:** Preview vẫn dùng `/chat` mặc định. Cờ `-chat-policy` bật gọi tên/reply và DM, đọc cài đặt hiện có từ PostgreSQL thử, không ghi DB. Khi đó cả `/chat` cũng qua cùng cổng; chat chưa có trong DB hay lỗi đọc đều không chạy model. Không giả lập reply tự động của forum thành lượt mới, nhưng gửi phản hồi đúng topic. Chưa thay luồng lọc MTProto hay trạng thái chặn tạm của Python.

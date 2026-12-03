# Vì sao S7 cần nhiều hơn một chấm đỏ

Tôi xây dựng Subsea Lens để giúp kỹ sư phân biệt số đo bất thường với nguyên nhân
có thể giải thích nó. Ví dụ đã lưu này có cảnh báo trên P2, P7 và P5, nhưng mỗi
nơi cần một cách kiểm tra khác nhau.

[English](S7_AGENT_INVESTIGATION_DEEP_DIVE.md) ·
[HTML](S7_AGENT_INVESTIGATION_DEEP_DIVE_VI.html) ·
[PDF](S7_AGENT_INVESTIGATION_DEEP_DIVE_VI.pdf)

## Giữ đúng lần chạy và cửa sổ số đo

S7 là mạng mô phỏng gồm bảy đoạn 1600 m, tổng cộng 112 cảm biến áp suất.
Ví dụ dùng seed 2026, cửa sổ `[60,120)` và đồng hồ nguồn 125 giây.
Áp suất “hiện tại” dưới đây là trung vị các số đo dùng được trong `[115,120)`.
Mức bình thường là trung vị của bộ tham chiếu riêng cho từng cảm biến.

Có 6623/6720 số đo dùng được, khoảng 98,56%. Đây là độ phủ số đo; phần kiểm tra
tình trạng cảm biến trong báo cáo chỉ bao phủ một phạm vi giới hạn.
[Tài liệu số đo](S7_SENSOR_DEEP_DIVE.md) giải thích công thức bằng cửa sổ sớm hơn
`[50,110)`.

Hai báo cáo lịch sử dùng cùng số đo nhưng đề xuất vùng ưu tiên khác nhau:

| Lần chạy | Root task | Đề xuất trên P5 |
|---|---|---|
| [A: báo cáo lưu trữ](evidence/diagnosis-first-v2-S7-120.json) | `95178929-c75b-5f84-9507-d9195a336311` | 600–1000 m, lấy trung điểm với trạm lân cận |
| [B: bản kiểm tra trace](evidence/s7-langfuse-trace-debug-summary.json) | `8801bed8-10f2-53c1-9c08-9e8ad1dcdc2e` | 700–900 m, tập trung hai trạm giảm mạnh nhất |

Cùng dữ liệu đầu vào không có nghĩa báo cáo AI sẽ dùng cùng câu chữ, lượt đọc
bổ sung hoặc khoảng kiểm tra. Đây là kết quả phát triển đã lưu; việc viết tài
liệu này không khởi động suy luận mới.

## P2: đối chiếu với thay đổi vận hành

| Cảm biến | Bình thường, bar | Hiện tại, bar | Chênh lệch |
|---|---:|---:|---:|
| P2-ST1-A | 79,08 | 79,47 | +0,39 |
| P2-ST1-B | 79,09 | 79,52 | +0,43 |

Hồ sơ `OP-P2-EXTENDED-001` mô tả thay đổi áp suất trên P2 từ giây 90–145,
dự kiến tăng khoảng 0,4 bar. Hồ sơ có thể đọc từ giây 100 nên dùng được ở đồng
hồ nguồn 125. Đoạn ống, chiều thay đổi, độ lớn và thời điểm đều phù hợp.

Các xung riêng trên P2-ST2-A vẫn cần kiểm tra riêng. Cửa sổ hiện tại cũng chưa
đo được diễn biến phục hồi tại giây 145.

## P7: kiểm tra đường thu thập dùng chung

Các trạm lẻ 1/3/5/7 dùng `gateway-P7-0`; các trạm chẵn dùng gateway 1.
Tám cảm biến A/B có thể cùng chịu một sai lệch chuyển đổi.

| Cảm biến | Gateway | Bình thường, bar | Hiện tại, bar |
|---|---|---:|---:|
| P7-ST1-A | 0 | 79,09 | 78,32 |
| P7-ST1-B | 0 | 79,08 | 78,32 |
| P7-ST2-A | 1 | 78,89 | 78,88 |
| P7-ST2-B | 1 | 78,89 | 78,90 |

Hồ sơ đã duyệt `MAINT-P7-GW-002` mô tả thử hiệu chuẩn từ giây 90, có thể gây
lệch khoảng -0,75 bar trên gateway 0; nó thay thế lịch cũ `MAINT-P7-GW-001`.
Nhóm cảm biến, thời gian và độ lệch phù hợp với số đo. Vì vậy nên kiểm tra
đường đo dùng chung, đồng thời giữ khả năng có sự kiện vật lý khác xảy ra.

## P5: ưu tiên vùng giảm mạnh hơn

Đây là mức giảm so với tham chiếu riêng của từng cảm biến:

| Vị trí trên P5 | A giảm, bar | B giảm, bar | Gateway |
|---|---:|---:|---|
| 500 m | 1,0046 | 0,9905 | 0 |
| 700 m | 1,3273 | 1,3527 | 1 |
| 900 m | 1,3194 | 1,2966 | 0 |
| 1100 m | 0,9215 | 0,9165 | 1 |

Hai trạm ở 700 và 900 m giảm mạnh nhất, qua hai gateway khác nhau. Các trạm
lân cận cũng giảm nhưng ít hơn. Tại 700 m, trung vị A/B giảm từ 77,60/77,63 bar
trong `[90,105)` xuống 77,19/77,16 bar trong `[105,120)`.
Mẫu giảm kéo dài, cùng xuất hiện ở A/B và có cấu trúc theo vị trí, nên P5 đáng
được ưu tiên kiểm tra.

Hồ sơ `DRAFT-P5-EXTENDED-001` chỉ là đề xuất thao tác van chưa duyệt.
Nhật ký vận hành cũng chưa đầy đủ. Cần giữ giới hạn này khi giải thích nguyên nhân.

![Các trạm P5 và khoảng ưu tiên của báo cáo A](images/s7-agent-inspection-story-vi.svg)

Báo cáo A tính `(500+700)/2 = 600 m` và `(900+1100)/2 = 1000 m`.
Báo cáo B chọn ngay vùng 700–900 m. Đây là hai đề xuất kiểm tra;
đường chạy AI hiện tại không bắt buộc áp dụng công thức trung điểm và chưa đo
được vị trí nguồn vật lý.

## Đọc bản sửa trong trace đã lưu

Trace B là `f96023e059e6586f6f9e136bf65cc8ba`. Bản kiểm tra gọn giữ định danh,
thống kê và nguồn xác minh. Trace có 67 observation: 5 lượt agent,
10 lượt model, 45 tool và 7 guardrail bằng mã. Ba lượt coordinator cùng hai
lượt specialist tạo thành năm observation agent.

Trong 45 tool, 36 lượt là intake bắt buộc do ứng dụng và chín lượt là lựa chọn
bổ sung của model. So sánh ban đầu dùng mốc 0/60/120 cho toàn bộ cảm biến;
một lượt bổ sung dùng 80/100/120 cho 24 cảm biến. Các mốc so sánh khác với
cửa sổ giám sát.

Bản nháp đầu viết rằng “some archived comparison bodies were unavailable”.
Bằng chứng không xác lập điều đó. Reviewer yêu cầu `revise`, tác giả xóa câu,
rồi reviewer trả `accept`. Cả bảy guardrail cấu trúc đều qua: kiểm tra một
review hợp lệ vẫn có thể đi kèm quyết định sửa nội dung.

Input/Output của cả 67 observation đều null. Tên hoạt động và thời gian đến
từ Langfuse; nội dung hồ sơ, câu sai và quyết định sửa được đối chiếu với dữ
liệu thực thi đã lưu cùng trace. Tài liệu tiếng Anh giữ định danh và hướng dẫn
[đọc execution](S7_AGENT_INVESTIGATION_DEEP_DIVE.md#inspect-a-saved-execution),
cùng lệnh tái tạo số đo offline.

## Dùng kết quả đúng phạm vi

Nhật ký vận hành là dữ liệu giả lập trong
[tệp nguồn](../fixtures/synthetic/extended-operational-history.json).
`history.search` tìm hồ sơ; `history.read` mở nội dung;
`history.compare` tính so sánh từ số đo. Hồ sơ tương lai bị loại theo đồng hồ
nguồn. Cần đọc nội dung gốc, trạng thái duyệt và phiên bản thay thế.

Khi gặp lỗi, giữ root task, cửa sổ và input hash; đọc lỗi sớm nhất, receipt và
mọi vòng review. Nếu chỉ sai lớp bản đồ, đối chiếu extraction với đúng báo cáo
đã được chấp nhận. Giữ lần lỗi trước khi tạo lần chạy mới.

Đây là minh họa dùng dữ liệu mô phỏng, hỗ trợ kỹ sư chọn việc cần kiểm tra.
Kiểm chứng thực địa, hiệu chỉnh chính sách và phê duyệt an toàn là công việc
riêng trước khi dùng vận hành. [Hướng dẫn chạy](DEMO_DETAILS.md) giữ cài đặt,
quyền truy cập, dữ liệu gửi tới dịch vụ model và kiểm soát trace.

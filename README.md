# Sổ tính xổ số

Ứng dụng web chạy local, lưu vé và kết quả đã đồng bộ vào SQLite.

## Chạy ứng dụng

Cần Python 3.10 trở lên; không cần cài thư viện ngoài.

```powershell
python server.py
```

Mở http://127.0.0.1:4173/. Tệp cơ sở dữ liệu được tạo tại `data/lottery.sqlite3`.
Máy cần kết nối Internet để lấy kết quả. Ứng dụng đồng bộ khi khởi động và
lặp lại mỗi 30 phút trong khoảng 07:00–22:00 khi server đang chạy; có thể bấm
**Cập nhật** để đồng bộ thủ công. Trang đang mở tự đọc lại kết quả mỗi 5 phút
và khi quay lại tab. Kết quả được giữ trong database nếu lần cập nhật sau gặp lỗi.

## Nguồn và phạm vi

Ứng dụng tổng hợp kết quả 3 miền từ [XSKT.com.vn](https://xskt.com.vn/), một
trang tổng hợp độc lập, không phải website của cơ quan xổ số nhà nước. Đây
không phải API chính thức; hãy kiểm tra lại với công ty xổ số phát hành vé
trước khi dùng kết quả để đối chiếu hoặc thanh toán.

Database `data/lottery.sqlite3` lưu danh sách khách hàng, nhiều dòng cược, hệ số
riêng của từng khách, tin nhắn chưa xử lý, cài đặt giao diện và kết quả theo
từng ngày. Thông tin nhập được tự lưu sau khi thay đổi; có thể dán cú
pháp `23b10n` (bao 2), `245b10n` hoặc `254xc10n` (bao 3),
`dau3b10n`/`duoi3b10n` (đầu/đuôi), `30dd10n` (đầu đuôi),
`Hà Nội:10.11dt10n` (đá thẳng),
`10.01.11dx3n` (xiên 3) và `10.01.11.12dx4n` (xiên 4). Tiền sau mã cược là
đơn vị nghìn đồng; loại xiên được xác định theo số lượng số trước `dx`, không
phải số tiền sau `dx`. Đá thẳng cần ghi tên đài; xiên không ghi tên đài sẽ dò
các số xuất hiện ở nhiều đài trong cùng kỳ, còn ghi tên đài thì giới hạn ở đài đó.

Mỗi khách có thể cài riêng hai hệ số (**Cò** và **Trúng**) cho từng loại cược.
Cò = tiền cược × hệ số cò; tiền trúng = tiền cược × hệ số trúng × số
lần/tổ hợp trúng. Ví dụ cược 10.000đ với hệ số trúng 75 và một lần trúng trả
750.000đ. **Bao 2 số** và **bao 3 số** dò đuôi tương ứng ở tất cả giải;
**Đầu** và **Đuôi** dò chữ số tương ứng của hai số cuối mỗi giải. **Đầu đuôi**
dò số hai chữ số ở G8 (G7 tại Miền Bắc) và hai số cuối giải Đặc biệt; mỗi kết
quả khớp tính một lần. Đề 2 số đã được bỏ khỏi cược mới, nhưng vé cũ vẫn được
giữ và đối chiếu. Tiền cược, hệ số và dữ liệu khách hàng được lưu trong SQLite.
Chỉ các kỳ kết quả đã được lấy khi ứng dụng đang chạy mới được ghi lại.

Các danh mục **Tổng quan**, **Khách hàng** và **Kết quả các miền** lần lượt hiển
thị tổng cược, cò, tiền trúng và chênh lệch cò − tiền trúng. Bảng hôm nay dựa
trên ngày nhập cược trên máy, trong khi tiền trúng được tính theo kỳ kết quả
đang chọn. Ngày nhập được lưu cùng từng dòng cược trong SQLite.

# Sổ tính xổ số

Ứng dụng web chạy local, lưu vé và kết quả đã đồng bộ vào SQLite.

## Chạy ứng dụng

Cần Python 3.10 trở lên; không cần cài thư viện ngoài.

```powershell
python app.py
```

Mở http://127.0.0.1:4173/. Tệp cơ sở dữ liệu được tạo tại `data/lottery.sqlite3`.
Máy cần kết nối Internet để lấy kết quả. Ứng dụng đồng bộ khi khởi động và
lặp lại mỗi 30 phút trong khoảng 07:00–22:00 khi server đang chạy; có thể bấm
**Cập nhật** để đồng bộ thủ công. Trang đang mở tự đọc lại kết quả mỗi 5 phút
và khi quay lại tab. Kết quả được giữ trong database nếu lần cập nhật sau gặp lỗi.

## Triển khai lên Render

Repository có `render.yaml` để tạo Web Service cùng persistent disk 1 GB tại
`/var/data`; SQLite được lưu ở `/var/data/lottery.sqlite3` nên còn sau khi
deploy/restart. Cấu hình dùng gói Render trả phí vì filesystem miễn phí không
bảo đảm lưu dữ liệu lâu dài. Tạo Blueprint từ repository này trên Render và
nhập secret `LOTTERY_INITIAL_ADMIN_PASSWORD` (ít nhất 11 ký tự) khi được hỏi.
Ở lần khởi động đầu tiên, ứng dụng tạo Admin với tên đăng nhập `admin` và lưu
mật khẩu dạng băm. Secret chỉ khởi tạo Admin khi database chưa có tài khoản;
không commit mật khẩu vào Git.

Sau khi deploy, mở URL HTTPS Render cấp và đăng nhập bằng Admin để quản lý sổ
và tạo tài khoản Nhân viên. Web Service mở truy cập qua Internet; dùng mật khẩu
mạnh, không chia sẻ URL/tài khoản không cần thiết, và sao lưu database định kỳ.
Giữ một instance để tránh nhiều tiến trình SQLite và đồng bộ kết quả đồng thời.

## Cài trên điện thoại và dùng chung dữ liệu

Ứng dụng là PWA, không phải tệp APK. Bố cục được tối ưu cho màn hình điện thoại;
trên Android dùng Chrome, trên iPhone dùng Safari và chọn **Thêm vào màn hình
chính**. Để cài PWA và dùng chung SQLite trên máy tính, điện thoại phải cùng
mạng Wi-Fi, còn máy tính cần bật ứng dụng và có một chứng chỉ HTTPS được điện
thoại tin cậy. Không mở ứng dụng ra Internet công cộng.

1. Trên máy tính, mở `http://127.0.0.1:4173/` và tạo mật khẩu cho tài khoản
   Admin đầu tiên (tên đăng nhập `admin`, tối thiểu 11 ký tự). Mật khẩu được
   lưu dạng băm trong SQLite; trình duyệt điện thoại sẽ yêu cầu đăng nhập bằng
   tài khoản này.
2. Tạo chứng chỉ HTTPS nội bộ có IP LAN của máy tính trong SAN bằng một CA
   nội bộ đáng tin cậy (ví dụ `mkcert`):

   ```powershell
   mkcert -install
   $lanIp = (Get-NetIPAddress -AddressFamily IPv4 |
     Where-Object { $_.IPAddress -notlike '127.*' -and $_.InterfaceAlias -notmatch 'vEthernet|Loopback' } |
     Select-Object -First 1 -ExpandProperty IPAddress)
   mkcert -cert-file data\lan-cert.pem -key-file data\lan-key.pem $lanIp localhost 127.0.0.1
   ```

   Cài và tin cậy CA gốc của `mkcert` trên điện thoại. Tệp CA lấy bằng lệnh
   `mkcert -CAROOT` (chỉ chuyển `rootCA.pem`, **không** chuyển `rootCA-key.pem`).
   Sau đó đặt hai biến môi trường trỏ đến chứng chỉ và khóa:

   ```powershell
   $env:LOTTERY_TLS_CERT = (Resolve-Path data\lan-cert.pem).Path
   $env:LOTTERY_TLS_KEY = (Resolve-Path data\lan-key.pem).Path
   python app.py
   ```

   Khóa riêng đặt trong `data/` (đã bỏ qua khỏi Git). Cổng HTTPS mặc định là
   `4174`; có thể đổi bằng `LOTTERY_LAN_PORT`.
3. Khởi động lại ứng dụng, mở `https://<địa-chỉ-máy-tính>:4174/` trên điện
   thoại, đăng nhập và thêm vào màn hình chính. Nếu Windows Firewall hỏi, chỉ
   cho phép trên mạng riêng đáng tin cậy.

Chỉ bật cổng HTTPS LAN khi đã thiết lập mật khẩu và cài chứng chỉ đáng tin cậy.
Mật khẩu, phiên đăng nhập và SQLite chỉ bảo vệ truy cập tới ứng dụng; HTTPS là
bắt buộc để tránh gửi mật khẩu qua Wi-Fi dưới dạng văn bản thuần.

## Tài khoản và phân quyền

Admin đăng nhập bằng `admin` và mật khẩu đã tạo ở bước đầu. Trong mục **Khách
hàng**, Admin có thể tạo tài khoản Nhân viên, khóa/mở khóa tài khoản và đặt lại
mật khẩu. Mật khẩu mới cần ít nhất 11 ký tự. Khóa tài khoản sẽ chấm dứt các
phiên đăng nhập hiện tại của tài khoản đó. Phiên phía server không tự hết hạn
và vẫn còn sau khi khởi động lại; cookie được lưu 400 ngày, gia hạn khi tiếp
tục sử dụng ứng dụng. Đăng xuất, đặt lại mật khẩu hoặc khóa tài khoản sẽ thu
hồi phiên.

Nhân viên đăng nhập bằng tên đăng nhập và mật khẩu do Admin cấp. Nhân viên có
thể thêm/sửa khách hàng, nhập/sửa vé và hệ số, xem lịch sử/kết quả; không thể
quản lý tài khoản. Cả hai vai trò đều cần đăng nhập trên máy tính và điện thoại.

## Nguồn và phạm vi

Ứng dụng tổng hợp kết quả 3 miền từ [XSKT.com.vn](https://xskt.com.vn/), một
trang tổng hợp độc lập, không phải website của cơ quan xổ số nhà nước. Đây
không phải API chính thức; hãy kiểm tra lại với công ty xổ số phát hành vé
trước khi dùng kết quả để đối chiếu hoặc thanh toán.

Database `data/lottery.sqlite3` lưu danh sách khách hàng, nhiều dòng cược, hệ số
riêng của từng khách, tin nhắn chưa xử lý, cài đặt giao diện và kết quả theo
từng ngày. Thông tin nhập được tự lưu sau khi thay đổi; có thể dán cú
pháp `23b10n` (bao 2), `245b10n` (bao 3), `245xc10n` (Xỉu chủ 3 số),
`dau3b10n`/`duoi3b10n` (đầu/đuôi), `30dd10n` (đầu đuôi),
`00.01da1n` (đá 2 số), `02.03.04da1n` (đá 3 số),
`11.22.33.44.55da1n` (đá 5 số), `Hà Nội:10.11dt10n` (đá thẳng),
`vt:23b10n` (đài Vũng Tàu), `hcm:245b10n` (Hồ Chí Minh),
`10.01.11dx3n` (xiên 3) và `10.01.11.12dx4n` (xiên 4). Viết tắt đài lấy
chữ cái đầu tên các từ, không phân biệt hoa/thường; nếu viết tắt trùng nhau
thì ghi tên đài đầy đủ. Có thể đặt dấu hai chấm hoặc khoảng trắng sau viết
tắt, ví dụ `bt 61b30n` là cược tại Bến Tre. Tiền sau mã cược là
đơn vị nghìn đồng; loại xiên được xác định theo số lượng số trước `dx`, không
phải số tiền sau `dx`. Đá thẳng cần ghi tên đài; xiên không ghi tên đài sẽ dò
các số xuất hiện ở nhiều đài trong cùng kỳ, còn ghi tên đài thì giới hạn ở đài đó.

Mỗi khách có thể cài riêng hai hệ số (**Cò** và **Trúng**) cho từng loại cược.
Hệ số tự lưu trong database theo tên khách hàng và được dùng lại khi thêm lại
cùng tên, kể cả sau khi xóa thẻ khách khỏi màn nhập cược.
Cò = tổng tiền cược × hệ số Cò; tiền trúng = tổng tiền cược sau hệ số loại cược ×
hệ số Trúng × số lần/tổ hợp trúng. Hệ số Trúng mới mặc định là 1; các hệ số đã
lưu được giữ nguyên và áp dụng cho tất cả loại cược.
Với **Bao 2 số** tại một đài Miền Trung/Nam, số tiền nhập được hiểu
là tiền mỗi lô: tổng tiền cược = tiền nhập × 18 lô. **Bao 3 số** ở một đài
Trung/Nam tính tiền cược = tiền nhập × 17 lô. Hệ số Cò áp dụng trên tổng tiền
cược; Trúng áp dụng trên tổng tiền cược sau hệ số loại cược. Có thể thêm hậu tố `2đ`/`2d`,
`3đ`/`3d` hoặc
`4đ`/`4d` ngay sau từng khoản cược để nhân số tiền cược lần lượt 2, 3 hoặc 4;
ví dụ `245b10n4d` tính thành 40.000đ tiền mỗi lô trước hệ số số lô của đài.
Cược **Xỉu chủ 3 số** chỉ dò G7 và 3 số cuối giải Đặc biệt, dùng cặp hệ số
Cò/Trúng riêng. Một đài tính tiền cược ×1; nếu chọn “Tất cả đài” thì tiền cược
nhân với số đài có kết quả trong kỳ. Khi ghi tên từng đài trong tin nhắn, mỗi
dòng tính một đài và được cộng lại. **Đá 2–5 số** tạo lần lượt 1, 3, 6 hoặc
10 cặp số; tiền cược tổng nhân với số cặp và nhân 36 cho mỗi đài miền Trung/Nam.
Cò áp dụng trên tổng tiền cược; Trúng áp dụng trên tổng tiền cược sau hệ số loại cược.
**Đầu đuôi** chỉ dò G8 (G7 ở
Miền Bắc, là vị trí đầu) và hai số cuối giải Đặc biệt (vị trí đuôi); tiền cược
đầu đuôi được nhân 2. **Bao 2 số** và **Bao 3 số** dò đuôi tương ứng ở tất cả
giải; **Đầu** và **Đuôi** dò chữ số tương ứng của hai số cuối mỗi giải.
Đề 2 số đã được bỏ khỏi cược mới, nhưng vé cũ vẫn được giữ và đối chiếu.
Tiền cược, hệ số và dữ liệu khách hàng được lưu trong SQLite.
Chỉ các kỳ kết quả đã được lấy khi ứng dụng đang chạy mới được ghi lại.

Các danh mục **Tổng quan**, **Khách hàng**, **Lịch sử theo ngày** và **Kết quả
các miền** lần lượt hiển thị tổng cược, thông tin khách hàng, số liệu từng ngày
nhập cược và kết quả Bắc/Trung/Nam. Tiền trúng của lịch sử được đối chiếu với
kết quả đã lưu của chính ngày đó; nếu nguồn chưa có kết quả, giao diện sẽ báo
chưa thể đối chiếu thay vì xem như không trúng. Ngày nhập được lưu cùng từng
dòng cược trong SQLite.

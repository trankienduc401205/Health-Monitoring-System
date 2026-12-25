# Vital Signs Monitor — ESP32-C3 + MAX30102 + LVGL (bản tích hợp thử nghiệm)

## Mục tiêu
Dùng thuật toán đo BPM/SpO2 và luồng HTTP/NTP từ sketch người dùng cung cấp, thay phần vẽ Adafruit_GFX bằng giao diện SquareLine + LVGL 8.3.x đã kiểm thử thành công trên LCD.

**Chưa biên dịch trên máy người dùng và chưa kiểm thử tích hợp trên phần cứng.** Đây là bản thử nghiệm, không phải firmware y tế. Không dùng để chẩn đoán hay ra quyết định sức khỏe.

## Cách dùng giai đoạn 1 (an toàn, không gửi dữ liệu)
1. Sao lưu sketch đang chạy. Giải nén ZIP, mở `VitalSigns_Monitor_Integrated.ino` trong thư mục cùng tên.
2. Board: ESP32-C3 SuperMini hoặc cấu hình board ESP32-C3 đang hoạt động.
3. Arduino IDE phải có: ESP32 board core, SparkFun MAX3010x, `spo2_algorithm.h` từ bộ thư viện/nguồn code cũ, Adafruit_GFX, Adafruit_ST7735_and_ST7789, LVGL **8.3.x**.
4. Dùng `D:\Arduino\libraries\lv_conf.h` đã Verify demo thành công; phải có màu RGB565/16, `LV_COLOR_16_SWAP 0`, font Montserrat 12/16/28 = 1.
5. Chưa sửa `ENABLE_NETWORK = false` trong `local_config.h`. Bấm **Verify** trước, chưa Upload.
6. Sau khi Verify thành công, nếu đã sao lưu bản gốc, Upload; kiểm tra No signal → Stabilizing → Measuring → giá trị BPM/SpO2 thật. Không có dữ liệu giả 78/98.
7. Đồng hồ giữ `--:--:--` ở giai đoạn 1 vì chưa bật Wi-Fi/NTP. Điều này là đúng.

## Giai đoạn 2 (chỉ sau khi đo thật và animation ổn định)
Trong `local_config.h` điền cấu hình Wi-Fi, server, Device ID và một API key **đã được cấp còn hiệu lực**. Đổi `ENABLE_NETWORK = true`, biên dịch lại. Khi chạy, nó sẽ kết nối Wi-Fi, đồng bộ NTP và gửi HTTP khi cả BPM/SpO2 hợp lệ theo logic cũ. Bảo vệ file cấu hình khỏi chia sẻ công khai và nên thay mới key nếu key cũ từng bị lộ.

## Hướng & chân kết nối (giữ từ sketch chạy thành công)
- ST7789: RST GPIO2, DC GPIO3, SCLK GPIO4, MOSI GPIO6, CS GPIO7; `setRotation(1)` **giữ nguyên**.
- MAX30102: SDA GPIO0, SCL GPIO1.
- Hai biểu tượng pulse (BPM: 380ms/chiều, SpO2: 830ms/chiều); dừng khi không có tín hiệu.

## Quy tắc hiển thị
- Không tín hiệu: hai biểu tượng đứng yên, status `No signal`.
- Đang ổn định: biểu tượng animate, status `Stabilizing`.
- Đang chờ giá trị mới: animate, status `Measuring`.
- Có chỉ số hợp lệ: ẩn icon tương ứng, hiện giá trị đo thật; nhãn dưới là `beats/min` và `%` hoặc các trạng thái ngưỡng BPM LOW/HIGH và O2 LOW/CRITICAL (như ngưỡng trong code cũ). Không phải AI.
- Khi dữ liệu cũ hoặc không hợp lệ: không giả vờ đang có số đo mới; quay lại trạng thái chờ.
- Chỉ số SpO2 <90 không đi qua bộ lọc hiện tại (vì bộ lọc chỉ nhận 90..100); nhãn O2 CRITICAL vẫn có trong logic trạng thái nhưng không thể phát sinh từ kết quả mới với thuật toán đang dùng.

## Ghi chú kỹ thuật
- Thay thế riêng display code bằng LVGL, giữ thuật toán xử lý sensor và HTTP của sketch gốc.
- Đang dùng `tft.writePixels(..., true, false)` giống bản LCD demo đã chạy. Nếu màn hình thực tế sai màu, cần đánh giá riêng byte order / color inversion; **không đổi rotation** nếu đã đúng.
- Wi-Fi/HTTP đồng bộ có thể làm animation gián đoạn khi mạng chậm, vì `HTTPClient` là lời gọi chặn (timeout gốc 2.5–3 giây). Sau khi kiểm thử, có thể tối ưu tác vụ mạng không chặn.
- Đừng áp dụng trực tiếp cho hệ thống đang chạy ổn định trước khi Verify và kiểm tra thử nghiệm.

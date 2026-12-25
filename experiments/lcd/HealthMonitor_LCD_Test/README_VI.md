# LCD standalone test (ESP32-C3 SuperMini / ST7789)

Mục đích: kiểm thử riêng LVGL UI, 2 icon phóng to/thu nhỏ và ẩn/hiện BPM/SpO2.
Không đọc MAX30102, không dùng Wi-Fi/NTP/HTTP, không dùng dữ liệu y tế thực tế.

1. Sao lưu firmware đo đang hoạt động. Test này là một sketch RIÊNG.
2. Arduino IDE -> Library Manager: cài LVGL **8.3.x**, Adafruit GFX Library, Adafruit ST7735 and ST7789 Library.
3. Bảo đảm lv_conf.h của LVGL đã được tạo đúng theo hướng dẫn của library:
   LV_COLOR_DEPTH 16, LV_COLOR_16_SWAP 0, LV_FONT_MONTSERRAT_12 1,
   LV_FONT_MONTSERRAT_16 1, LV_FONT_MONTSERRAT_28 1.
4. Mở HealthMonitor_LCD_Test.ino trong thư mục này, chọn ESP32-C3 SuperMini, cổng COM, nạp sketch.
5. Kết quả mong muốn: giao diện chờ với tim và giọt nước chuyển động; sau 6 giây hiện số DEMO 78 BPM / 98% rồi quay lại chờ. Đồng hồ là thời gian chạy từ khi khởi động, KHÔNG phải NTP.
6. Nếu đảo màu hoặc xoay sai, kiểm tra lv_conf.h / flushLCD / tft.setRotation(1). Không đổi orientation ở SquareLine trước khi thử trực tiếp.

Quan trọng: chưa biên dịch và nạp thử trên phần cứng thực tế; đây là bản chuẩn bị để kiểm thử. Không dùng thay thế firmware hiện tại.

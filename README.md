# Health Monitoring System — Hệ thống giám sát sức khỏe

Đồ án sử dụng ESP32-C3, MAX30102, màn hình ST7789 240×240 và giao diện LVGL để theo dõi BPM, SpO₂; Flask/SQLite tiếp nhận dữ liệu và hiển thị trên web dashboard. AI Decision Tree phân loại xu hướng của từng chỉ số. Dự án học tập, không phải thiết bị y tế và không dùng để chẩn đoán.

## Cấu trúc repository

```text
Health-Monitoring-System/
├── firmware/mophong/       # Sketch chính dự kiến và UI LVGL
├── backend/               # Flask, API, static, templates, tests, notebook AI
├── data/                  # Artifact Decision Tree v2
├── hardware/              # Thiết kế vỏ STL
├── experiments/           # LCD, firmware tích hợp cũ, TinyML, thử AI
├── docs/                  # Ghi chú tổng hợp và kiểm tra
├── .gitignore
└── README.md
```

## 1. Chạy web dashboard demo (Windows PowerShell)

Từ thư mục repository, dùng Python đã cài trên máy:

```powershell
cd backend
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -u -B local_dashboard_demo.py
```

Mở http://127.0.0.1:8012/login. Tên đăng nhập `demo-user` (có dữ liệu) hoặc `demo-empty` (trống); lấy mật khẩu tạm từ terminal. Dữ liệu demo là dữ liệu tổng hợp và lưu vào thư mục tạm. Dừng bằng Ctrl+C. Chế độ này chỉ bind loopback, không phải chế độ nhận dữ liệu từ ESP32 qua LAN. Script gốc yêu cầu Windows; không bỏ kiểm tra này.

## 2. Firmware chính dự kiến

Mở `firmware/mophong/mophong.ino` bằng Arduino IDE. Cài ESP32 board core, SparkFun MAX3010x (bao gồm `spo2_algorithm.h`), Adafruit GFX, Adafruit ST7735 and ST7789, LVGL 8.3.x. Dùng `lv_conf.h` tương thích từ máy đã chạy thành công; file này chưa có trong ZIP gốc. Tài liệu firmware thử nghiệm ghi RGB565/16, `LV_COLOR_16_SWAP 0`, font Montserrat 12/16/28 bật.

Sao chép `device_secrets.example.h` thành `device_secrets.h` trong cùng thư mục, điền Wi-Fi, URL server LAN, Device ID và Device API Key được cấp hợp lệ. Không commit file cấu hình thật. Verify trước khi upload.

| Thiết bị | Chân ESP32-C3 |
|---|---|
| MAX30102 SDA/SCL | GPIO0 / GPIO1 |
| ST7789 RST/DC | GPIO2 / GPIO3 |
| ST7789 SCLK/MOSI/CS | GPIO4 / GPIO6 / GPIO7 |

## 3. Kết nối thiết bị thật (LAN)

`backend/local_lan_device_demo.py` là chế độ demo LAN tạm thời; `backend/local_health_monitor_runtime.py` là runtime lưu SQLite riêng. Cổng mặc định 8014. Xem tham số và các điều kiện bảo vệ dữ liệu trong source. Cần địa chỉ IPv4 LAN của máy, Device ID, API key đã cấp, và cấu hình bí mật theo chế độ. Không dùng database production/staging hiện có làm database demo. `Start-HealthMonitor.example.ps1` là mẫu launcher, cần cấu hình riêng về tài khoản Windows, kho bí mật và các tích hợp; không phải script chạy ngay. Xem thêm `backend/STAGING_EMAIL_OTP.md` và `backend/STAGING_TELEGRAM.md` cho chế độ staging.

## 4. AI và dữ liệu

`backend/ai_trends.py` định nghĩa feature và phân loại xu hướng; `backend/ai_trend_artifact.py` kiểm tra artifact trước khi nạp. `data/health_monitor_trends_v2.joblib` có SHA-256 trùng giá trị được phê duyệt trong code. Notebook `backend/notebooks/health_monitor_ai_v2_colab.ipynb` yêu cầu `ai_trends.py` và CSV đo thật `Health_data_measure (1).csv` — CSV không được đóng gói vì chưa xác minh quyền công khai. Artifact yêu cầu metadata phiên bản cụ thể; xem ghi chú kiểm tra, không tự sửa hash hoặc bỏ kiểm tra. TinyML trong `experiments/tinyml` là nghiên cứu riêng, không đồng nghĩa đang chạy trong firmware chính.

## 5. Kiểm thử và giới hạn

Các test gốc được giữ trong `backend/tests`. Có thể cài pytest và chạy `python -m pytest tests` trong môi trường đã cài dependencies; xem trước điều kiện Windows và cấu hình của từng test. Bản tổng hợp mới chỉ qua kiểm tra tĩnh, chưa xác nhận chạy server, nạp model, compile Arduino hay kiểm thử thiết bị thật. Xem [ghi chú tổng hợp](docs/REPOSITORY_REVIEW.md).

## 6. Đưa lên GitHub

Kiểm tra lại secrets và quyền công khai dữ liệu; ưu tiên repository Private. Tạo repository trống trên GitHub rồi từ thư mục gốc:

```bash
git init
git add .
git status
git commit -m "Initial commit: health monitoring system"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/YOUR_REPOSITORY.git
git push -u origin main
```

Chưa có giấy phép mã nguồn được xác định; không tự gán license cho đồ án hoặc tài sản bên thứ ba.


## Source thiết kế giao diện LCD

`design/lcd-squareline-export/` lưu nguyên trạng 12 file export được bổ sung từ SquareLine Studio 1.6.2, project `Health_Monitor_LCD`. Đây là bản lưu tham khảo, không nằm trong đường dẫn biên dịch của sketch Arduino. 10 file giống bản firmware; hai file `ui_img_*.c` sử dụng descriptor LVGL 9 trong khi firmware sử dụng API LVGL 8. Không ghi đè hai file ảnh trong `firmware/mophong/src/ui/` bằng bản export này. Bản firmware giữ nguyên, chưa kiểm chứng bằng biên dịch hoặc thiết bị thật.

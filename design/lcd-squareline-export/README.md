# LCD UI — SquareLine export (reference only)

Bản lưu nguyên trạng 12 file người dùng bổ sung. Project `Health_Monitor_LCD`, SquareLine Studio 1.6.2; header khai báo LVGL 8.3.11.

- 10 file trùng byte với `firmware/mophong/src/ui/`.
- Hai file ảnh `ui_img_84752660.c` (BPM) và `ui_img_725779740.c` (SpO2) dùng `lv_image_dsc_t`, `LV_COLOR_FORMAT_I8`, `LV_IMAGE_HEADER_MAGIC` của LVGL 9.
- Sketch chính dùng `lv_disp_drv_t` và các descriptor ảnh LVGL 8. Giữ nguyên code đang có trong firmware; không compile chung thư mục này hoặc copy đè file ảnh.
- Đây là mã C export, không phải project thiết kế SquareLine có thể mở để chỉnh sửa trực quan. Chưa có file `lv_conf.h` trong 12 file bổ sung.
- Chưa biên dịch Arduino hoặc kiểm tra hiển thị trên phần cứng.

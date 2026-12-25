"use strict";

const page = document.body.dataset.page;
let csrfToken = null;
let activeSession = null;
let patients = [];
let pollTimer = null;
let pollInFlight = false;
let pollingActive = false;
let pollingController = null;
let adminLastMeasurementId;
let userLastMeasurementId;
let userAiRefreshAt = null;
let userLastMeasurements = [];
let userChartMeasurements = [];
let selectedChartRange = "24h";
let chartRangeRequestId = 0;
let aiRangeRequestId = 0;
let userLastMonitoringSnapshot = null;
let userLastAiPayload = null;
let userProfile = null;
let userAccount = null;
const POLL_INTERVAL_MS = 2000;
const STALE_AFTER_MS = 30000;
const AI_STALE_AFTER_MS = 10 * 60 * 1000;
const MAX_CHART_DISPLAY_POINTS = 360;
const LANGUAGE_STORAGE_KEY = "healthMonitorLanguage";
const SUPPORTED_LANGUAGES = new Set(["vi", "en"]);
const translations = {
  vi: {
    "charts.rangeLabel": "Khoảng thời gian biểu đồ", "charts.range1h": "1 giờ", "charts.range24h": "24 giờ", "charts.range7d": "7 ngày",
    "ai.period.1h": "Phân tích trong 1 giờ gần nhất", "ai.period.24h": "Phân tích trong 24 giờ gần nhất", "ai.period.7d": "Phân tích trong 7 ngày gần nhất",
    "ai.latestData": "Dữ liệu mới nhất: {time}",
    "errors.admin_authorization_required": "Cần hoàn tất OTP Telegram của ADMIN để truy cập khu vực này.", "errors.admin_telegram_not_configured": "Tài khoản ADMIN chưa được liên kết với Telegram đã xác minh.", "errors.admin_login_challenge_not_found": "Phiên xác thực ADMIN không hợp lệ hoặc đã hết hạn.", "errors.admin_otp_already_used": "Mã OTP ADMIN này đã được sử dụng hoặc không còn hiệu lực.", "errors.admin_otp_expired": "Mã OTP ADMIN đã hết hạn. Vui lòng đăng nhập lại.", "errors.admin_otp_locked": "Phiên OTP ADMIN đã bị khóa do nhập sai quá số lần cho phép.",
    "language.selector": "Chọn ngôn ngữ", "brand.subtitle": "Theo dõi dấu hiệu sinh tồn", "auth.systemIntro": "Giới thiệu hệ thống",
    "actions.login": "Đăng nhập", "actions.register": "Đăng ký", "actions.logout": "Đăng xuất", "actions.continue": "Tiếp tục", "actions.processing": "Đang xử lý...", "actions.authenticating": "Đang xác thực...", "actions.loggingOut": "Đang thoát...", "actions.verifyActivate": "Xác thực và kích hoạt", "actions.resendOtp": "Gửi lại OTP", "actions.backLogin": "Quay lại đăng nhập",
    "fields.username": "Tên đăng nhập", "fields.password": "Mật khẩu", "fields.confirmPassword": "Xác nhận mật khẩu",
    "login.title": "Đăng nhập | Vital Signs Monitor", "login.hero": "Theo dõi chỉ số sức khỏe rõ ràng, đúng người.", "login.heroBody": "Hệ thống hỗ trợ theo dõi BPM và SpO₂ theo từng hồ sơ người dùng.", "login.pointRealtime": "Dữ liệu thời gian thực", "login.pointSecure": "Truy cập được bảo vệ", "login.pointAi": "Phân tích xu hướng AI-V2", "login.securePortal": "Cổng truy cập bảo mật", "login.description": "Đăng nhập để xem hồ sơ sức khỏe và dữ liệu thiết bị của bạn.", "login.noAccount": "Chưa có tài khoản?",
    "register.title": "Đăng ký | Vital Signs Monitor", "register.hero": "Tạo tài khoản để theo dõi dữ liệu sức khỏe của riêng bạn.", "register.heroBody": "Đăng ký an toàn bằng tên đăng nhập và mật khẩu; dữ liệu luôn được giới hạn theo hồ sơ của bạn.", "register.pointSecure": "Mật khẩu được bảo vệ", "register.pointPrivate": "Dữ liệu theo đúng hồ sơ", "register.pointRealtime": "Theo dõi theo thời gian thực", "register.newAccount": "Tài khoản mới", "register.passwordRule": "Mật khẩu cần 8–128 ký tự và không được là mật khẩu phổ biến hoặc quá dễ đoán.", "register.passwordHint": "Tối thiểu 8 ký tự. Không bắt buộc chữ hoa, chữ số hoặc ký tự đặc biệt.", "register.hasAccount": "Đã có tài khoản?", "register.requestSaved": "Đã lưu yêu cầu", "register.linkTelegram": "Liên kết Telegram", "register.notActivated": "Tài khoản chưa được kích hoạt. Hãy liên kết Telegram để nhận OTP.", "register.otpLabel": "Mã OTP 6 chữ số", "register.activated": "Tài khoản đã được tạo", "register.activatedDescription": "Bạn có thể đăng nhập ngay bằng tên đăng nhập và mật khẩu vừa đăng ký.",
    "adminOtp.eyebrow": "Xác thực ADMIN", "adminOtp.heading": "Nhập OTP Telegram", "adminOtp.description": "Mã OTP ngắn hạn đã được gửi đến Telegram đã liên kết của ADMIN.", "adminOtp.label": "Mã OTP 6 chữ số", "adminOtp.verify": "Xác thực và vào Dashboard",
    "nav.primary": "Điều hướng chính", "nav.overview": "Tổng quan", "nav.measurements": "Chỉ số đo", "nav.charts": "Biểu đồ", "nav.ai": "AI-V2", "nav.history": "Lịch sử", "nav.localSystem": "Hệ thống theo dõi cục bộ",
    "dashboard.title": "Bảng điều khiển | Vital Signs Monitor", "dashboard.userRole": "Người dùng", "dashboard.greeting": "Tổng quan", "dashboard.overviewHeading": "Xin chào!", "dashboard.greetingLoading": "Xin chào!", "dashboard.personalGreeting": "Xin chào, {username}!", "dashboard.overviewDescription": "Theo dõi BPM, SpO₂ và xu hướng dữ liệu gần nhất từ thiết bị.", "dashboard.account": "Tài khoản", "dashboard.device": "Thiết bị", "dashboard.latestMetrics": "Chỉ số mới nhất", "dashboard.latestBpm": "Nhịp tim", "dashboard.latestSpo2": "SpO₂", "dashboard.latestMeasurement": "Lần đo gần nhất", "dashboard.patientCode": "Mã hồ sơ: {value}",
    "footer.projectInfo": "Đồ án chuyên ngành", "footer.university": "Trường Đại học Tôn Đức Thắng", "footer.faculty": "Khoa Điện - Điện tử", "footer.program": "Electronics - Telecommunication Engineering", "footer.studentInfo": "Thông tin sinh viên", "footer.studentName": "Trần Kiến Đức", "footer.studentId": "MSSV: 423H0027", "footer.contact": "Liên hệ", "footer.copyright": "© 2026 Trần Kiến Đức. Bảo lưu mọi quyền.", "footer.gmailAria": "Gửi email đến trankienduc401205@gmail.com", "footer.studentEmailAria": "Gửi email đến 423H0027@student.tdtu.edu.vn",
    "admin.title": "ADMIN | Vital Signs Monitor", "admin.readOnly": "ADMIN · Chỉ đọc", "admin.eyebrow": "Báo cáo hệ thống", "admin.heading": "Dashboard quản trị", "admin.description": "Theo dõi tài khoản và dữ liệu đo trên toàn hệ thống ở chế độ chỉ đọc.", "admin.noChanges": "Không có quyền chỉnh sửa", "admin.accountsEyebrow": "Tài khoản", "admin.accountsHeading": "Người dùng đã đăng ký", "admin.username": "Tên đăng nhập", "admin.patientCode": "Mã hồ sơ", "admin.fullName": "Họ tên", "admin.accountStatus": "Trạng thái", "admin.measurementCount": "Số phép đo", "admin.historyEyebrow": "Báo cáo đo", "admin.historyHeading": "Lịch sử toàn hệ thống", "admin.filterUser": "Người dùng", "admin.allUsers": "Tất cả người dùng", "admin.fromTime": "Từ thời điểm", "admin.toTime": "Đến thời điểm", "admin.applyFilter": "Lọc dữ liệu", "admin.resetFilter": "Đặt lại", "admin.noMeasurements": "Không có dữ liệu đo phù hợp.", "admin.session": "Phiên đo", "admin.previous": "Trang trước", "admin.next": "Trang sau", "admin.pageStatus": "Trang {page}/{pages} · {total} bản ghi", "admin.active": "Đang hoạt động", "admin.inactive": "Đã vô hiệu hóa", "admin.noSession": "Không có phiên",
    "device.eyebrow": "Dữ liệu thiết bị", "device.heading": "Thiết bị, phiên đo và độ mới dữ liệu", "device.latest": "Thiết bị gần nhất", "device.session": "Phiên đo", "device.freshness": "Trạng thái dữ liệu", "device.currentStatus": "Tình trạng hiện tại", "device.freshnessNote": "Trạng thái này phản ánh thời điểm nhận mẫu đo, không khẳng định thiết bị đang kết nối hay ngắt kết nối.", "device.notRecorded": "Chưa ghi nhận", "device.activeSession": "Đang đo · Phiên #{value}", "device.noActiveSession": "Không có phiên đang hoạt động", "device.noSession": "Chưa có phiên đo", "device.dataReceived": "Đã nhận dữ liệu từ thiết bị", "device.staleData": "Đã hơn 30 giây chưa nhận mẫu đo mới", "device.waiting": "Đang chờ mẫu đo mới", "device.noEvidence": "Chưa có dữ liệu thiết bị", "device.serverUnavailable": "Không thể cập nhật dữ liệu từ máy chủ",
    "charts.eyebrow": "Dữ liệu theo thời gian", "charts.heading": "Biểu đồ chỉ số đo", "charts.bpm": "Nhịp tim", "charts.loadingBpm": "Đang tải biểu đồ BPM...", "charts.loadingSpo2": "Đang tải biểu đồ SpO₂...", "charts.noValidData": "Chưa có dữ liệu {metric} hợp lệ để vẽ biểu đồ.", "charts.chartTitle": "Biểu đồ {metric} theo thời gian", "charts.chartDescription": "{count} mẫu hợp lệ, hiển thị theo giờ Việt Nam.", "charts.loadError": "Không thể tải dữ liệu biểu đồ. Hệ thống sẽ tự thử lại.",
    "ai.heading": "Phân tích xu hướng AI", "ai.notAnalyzed": "Chưa phân tích", "ai.analyzing": "Đang phân tích...", "ai.samplesPending": "Chưa đủ dữ liệu", "ai.dataEnough": "Đủ dữ liệu", "ai.dataInsufficient": "Chưa đủ dữ liệu", "ai.preparing": "Đang chuẩn bị kết quả xu hướng.", "ai.disclaimer": "Kết quả AI chỉ mang tính tham khảo về xu hướng dữ liệu, không dùng để chẩn đoán y khoa.", "ai.clinicalFooter": "Nếu bạn cảm thấy không khỏe hoặc có lo ngại về các kết quả đo lặp lại, hãy tham khảo nhân viên y tế để được kiểm tra.", "ai.analyzed": "Đã phân tích", "ai.dataStale": "Dữ liệu đã cũ", "ai.insufficient": "Chưa đủ dữ liệu", "ai.partial": "Kết quả chưa đầy đủ", "ai.resultUnavailable": "Chưa có kết quả", "ai.noTime": "Chưa có thời điểm phân tích", "ai.unavailable": "Không thể cập nhật", "ai.retry": "Vui lòng thử lại sau",
    "ai.label.INCREASING": "Xu hướng tăng", "ai.label.DECREASING": "Xu hướng giảm", "ai.label.STABLE": "Tương đối ổn định", "ai.label.FLUCTUATING": "Dao động", "ai.label.INSUFFICIENT_DATA": "Chưa đủ dữ liệu", "ai.label.UNKNOWN": "Chưa có kết quả",
    "ai.recommendation.INCREASING": "Bạn có thể nghỉ ngơi vài phút, sau đó đo lại để tiếp tục theo dõi xu hướng.", "ai.recommendation.DECREASING": "Hãy giữ tư thế thoải mái, nghỉ ngơi và thực hiện phép đo tiếp theo.", "ai.recommendation.STABLE": "Các giá trị gần đây có xu hướng ổn định. Bạn có thể tiếp tục theo dõi.", "ai.recommendation.FLUCTUATING": "Dữ liệu có sự dao động. Hãy giữ cảm biến cố định và đo lại khi nghỉ ngơi.", "ai.recommendation.INSUFFICIENT_DATA": "Cần thêm các phép đo hợp lệ trước khi phân tích xu hướng.", "ai.recommendation.STALE_DATA": "Dữ liệu đo đã cũ. Vui lòng thực hiện phép đo mới để tiếp tục phân tích xu hướng.", "ai.recommendation.UNKNOWN": "Hiện chưa có kết quả xu hướng đáng tin cậy. Vui lòng tiếp tục theo dõi dữ liệu.",
    "history.eyebrow": "Theo dõi cá nhân", "history.heading": "Lịch sử đo", "history.empty": "Chưa có dữ liệu đo", "history.time": "Thời gian", "history.bpm": "Nhịp tim", "history.type": "Loại dữ liệu", "history.device": "Thiết bị", "history.demo": "Demo", "history.real": "Thực tế", "history.loadError": "Không thể tải lịch sử đo. Hệ thống sẽ tự thử lại.",
    "states.loading": "Đang tải...", "states.loadingData": "Đang tải dữ liệu...", "states.loadingProfile": "Đang tải hồ sơ...", "states.checking": "Đang kiểm tra...", "states.noData": "Chưa có dữ liệu", "states.recent": "Đã nhận mẫu gần đây", "states.newData": "Có dữ liệu mới", "states.measuring": "Đang đo", "states.stale": "Chưa có mẫu mới", "states.updateError": "Không thể cập nhật", "states.completed": "Hoàn tất",
    "registration.passwordShort": "Mật khẩu phải có ít nhất 8 ký tự.", "registration.passwordLong": "Mật khẩu không được vượt quá 128 ký tự.", "registration.passwordWeak": "Mật khẩu này quá phổ biến hoặc dễ đoán. Vui lòng chọn mật khẩu khác.", "registration.confirmRequired": "Vui lòng nhập lại mật khẩu để xác nhận.", "registration.passwordMismatch": "Hai mật khẩu không khớp.", "registration.resendAfter": "Có thể gửi lại sau {seconds} giây.", "registration.canResend": "Bạn có thể yêu cầu OTP mới.", "registration.sendingOtp": "Đang gửi OTP...", "registration.otpSent": "OTP đã được gửi tới Telegram đã liên kết.", "registration.linked": "Đã liên kết Telegram. OTP sẽ được gửi vào cuộc trò chuyện riêng với Bot.", "registration.creatingLink": "Đang tạo liên kết...", "registration.linkShortLived": "Liên kết chỉ có hiệu lực trong thời gian ngắn và dùng được một lần.", "registration.verifying": "Đang xác thực...", "registration.attemptsRemaining": "Còn {count} lần thử.", "registration.creatingRequest": "Đang tạo yêu cầu...",
    "errors.generic": "Có lỗi xảy ra.", "errors.invalid_credentials": "Tên đăng nhập hoặc mật khẩu không đúng.", "errors.authentication_required": "Phiên đăng nhập đã hết hạn.", "errors.forbidden": "Bạn không có quyền thực hiện thao tác này.", "errors.too_many_requests": "Bạn đã gửi quá nhiều yêu cầu. Vui lòng thử lại sau.", "errors.invalid_username": "Tên đăng nhập không hợp lệ.", "errors.invalid_email": "Địa chỉ email không hợp lệ.", "errors.invalid_password": "Mật khẩu không đáp ứng yêu cầu bảo mật.", "errors.passwords_do_not_match": "Mật khẩu xác nhận không khớp.", "errors.username_unavailable": "Tên đăng nhập không khả dụng.", "errors.email_unavailable": "Địa chỉ email đã được sử dụng hoặc đang chờ xác thực.", "errors.registration_not_found": "Không tìm thấy yêu cầu đăng ký.", "errors.registration_expired": "Yêu cầu đăng ký đã hết hạn. Vui lòng đăng ký lại.", "errors.telegram_not_configured": "Liên kết Telegram chưa được cấu hình.", "errors.telegram_link_invalid": "Liên kết Telegram không hợp lệ hoặc đã được sử dụng.", "errors.telegram_identity_already_linked": "Tài khoản Telegram này đã được liên kết.", "errors.telegram_not_linked": "Bạn cần liên kết Telegram trước khi nhận OTP.", "errors.otp_not_configured": "Dịch vụ OTP chưa được cấu hình.", "errors.otp_resend_cooldown": "Vui lòng chờ trước khi gửi lại OTP.", "errors.otp_send_limit_reached": "Bạn đã đạt giới hạn gửi OTP.", "errors.telegram_delivery_failed": "Không thể gửi OTP qua Telegram. Vui lòng thử lại sau.", "errors.email_delivery_failed": "Không thể gửi OTP qua email. Vui lòng thử lại sau.", "errors.email_not_configured": "Yêu cầu đăng ký không có địa chỉ email hợp lệ.", "errors.invalid_otp_format": "OTP phải gồm đúng 6 chữ số.", "errors.invalid_otp": "Mã OTP không đúng.", "errors.otp_expired": "Mã OTP đã hết hạn. Vui lòng gửi lại mã mới.", "errors.otp_locked": "Mã OTP đã bị khóa do nhập sai quá số lần cho phép.", "errors.otp_not_sent": "OTP chưa được gửi.", "errors.otp_already_used": "OTP này đã được sử dụng.", "errors.registration_conflict": "Không thể kích hoạt do tài khoản đã được sử dụng.", "errors.registration_not_pending": "Yêu cầu đăng ký không còn ở trạng thái chờ.", "errors.patient_code_already_exists": "Mã bệnh nhân đã tồn tại.", "errors.patient_already_has_account": "Hồ sơ này đã có tài khoản.", "errors.username_or_patient_already_linked": "Tên đăng nhập đã tồn tại hoặc hồ sơ đã được liên kết.", "errors.measurement_session_already_active": "Đang có một phiên đo hoạt động.", "errors.session_switch_guard_active": "Vui lòng chờ hết khoảng bảo vệ trước khi bắt đầu phiên mới.", "errors.no_active_measurement_session": "Chưa có phiên đo hoạt động.", "errors.health_profile_unavailable": "Tài khoản chưa có hồ sơ sức khỏe nội bộ.", "errors.ai_unavailable": "Dịch vụ phân tích AI hiện chưa sẵn sàng.", "errors.retryAfter": "Vui lòng thử lại sau {seconds} giây."
  },
  en: {
    "charts.rangeLabel": "Chart time range", "charts.range1h": "1 hour", "charts.range24h": "24 hours", "charts.range7d": "7 days",
    "ai.period.1h": "Analysis over the last 1 hour", "ai.period.24h": "Analysis over the last 24 hours", "ai.period.7d": "Analysis over the last 7 days",
    "ai.latestData": "Latest data: {time}",
    "errors.admin_authorization_required": "Complete ADMIN Telegram OTP verification to access this area.", "errors.admin_telegram_not_configured": "The ADMIN account is not linked to a verified Telegram identity.", "errors.admin_login_challenge_not_found": "The ADMIN verification session is invalid or expired.", "errors.admin_otp_already_used": "This ADMIN OTP has already been used or is no longer valid.", "errors.admin_otp_expired": "The ADMIN OTP expired. Please sign in again.", "errors.admin_otp_locked": "The ADMIN OTP session was locked after too many incorrect attempts.",
    "language.selector": "Select language", "brand.subtitle": "Vital signs monitoring", "auth.systemIntro": "System introduction",
    "actions.login": "Sign in", "actions.register": "Register", "actions.logout": "Sign out", "actions.continue": "Continue", "actions.processing": "Processing...", "actions.authenticating": "Signing in...", "actions.loggingOut": "Signing out...", "actions.verifyActivate": "Verify and activate", "actions.resendOtp": "Resend OTP", "actions.backLogin": "Back to sign in",
    "fields.username": "Username", "fields.password": "Password", "fields.confirmPassword": "Confirm password",
    "login.title": "Sign in | Vital Signs Monitor", "login.hero": "Clear health monitoring for the right person.", "login.heroBody": "Monitor BPM and SpO₂ data for each individual health profile.", "login.pointRealtime": "Real-time data", "login.pointSecure": "Protected access", "login.pointAi": "AI-V2 trend analysis", "login.securePortal": "Secure access portal", "login.description": "Sign in to view your health profile and device data.", "login.noAccount": "No account yet?",
    "register.title": "Register | Vital Signs Monitor", "register.hero": "Create an account to monitor your personal health data.", "register.heroBody": "Register securely with a username and password; your data remains limited to your profile.", "register.pointSecure": "Protected password", "register.pointPrivate": "Profile-scoped data", "register.pointRealtime": "Real-time monitoring", "register.newAccount": "New account", "register.passwordRule": "Use 8–128 characters and avoid common or easily guessed passwords.", "register.passwordHint": "At least 8 characters. Uppercase letters, numbers, and symbols are optional.", "register.hasAccount": "Already have an account?", "register.requestSaved": "Request saved", "register.linkTelegram": "Link Telegram", "register.notActivated": "Your account is not active yet. Link Telegram to receive an OTP.", "register.otpLabel": "6-digit OTP", "register.activated": "Account created", "register.activatedDescription": "You can sign in now with the username and password you registered.",
    "adminOtp.eyebrow": "ADMIN verification", "adminOtp.heading": "Enter Telegram OTP", "adminOtp.description": "A short-lived OTP was sent to the ADMIN's linked Telegram account.", "adminOtp.label": "6-digit OTP", "adminOtp.verify": "Verify and open Dashboard",
    "nav.primary": "Primary navigation", "nav.overview": "Overview", "nav.measurements": "Measurements", "nav.charts": "Charts", "nav.ai": "AI-V2", "nav.history": "History", "nav.localSystem": "Local monitoring system",
    "dashboard.title": "Dashboard | Vital Signs Monitor", "dashboard.userRole": "User", "dashboard.greeting": "Overview", "dashboard.overviewHeading": "Hello!", "dashboard.greetingLoading": "Hello!", "dashboard.personalGreeting": "Hello, {username}!", "dashboard.overviewDescription": "Monitor the latest BPM, SpO₂, and data trends from your device.", "dashboard.account": "Account", "dashboard.device": "Device", "dashboard.latestMetrics": "Latest measurements", "dashboard.latestBpm": "Heart Rate", "dashboard.latestSpo2": "SpO₂", "dashboard.latestMeasurement": "Latest Reading", "dashboard.patientCode": "Profile code: {value}",
    "footer.projectInfo": "Individual Project", "footer.university": "Ton Duc Thang University", "footer.faculty": "Faculty of Electrical and Electronics Engineering", "footer.program": "Electronics - Telecommunication Engineering", "footer.studentInfo": "Student Information", "footer.studentName": "Tran Kien Duc", "footer.studentId": "Student ID: 423H0027", "footer.contact": "Contact", "footer.copyright": "© 2026 Tran Kien Duc. All rights reserved.", "footer.gmailAria": "Send an email to trankienduc401205@gmail.com", "footer.studentEmailAria": "Send an email to 423H0027@student.tdtu.edu.vn",
    "admin.title": "ADMIN | Vital Signs Monitor", "admin.readOnly": "ADMIN · Read only", "admin.eyebrow": "System reports", "admin.heading": "Administration Dashboard", "admin.description": "Review registered accounts and system-wide measurements in read-only mode.", "admin.noChanges": "No modification access", "admin.accountsEyebrow": "Accounts", "admin.accountsHeading": "Registered users", "admin.username": "Username", "admin.patientCode": "Profile code", "admin.fullName": "Full name", "admin.accountStatus": "Status", "admin.measurementCount": "Measurements", "admin.historyEyebrow": "Measurement report", "admin.historyHeading": "System-wide history", "admin.filterUser": "User", "admin.allUsers": "All users", "admin.fromTime": "From", "admin.toTime": "To", "admin.applyFilter": "Apply filters", "admin.resetFilter": "Reset", "admin.noMeasurements": "No matching measurements.", "admin.session": "Session", "admin.previous": "Previous", "admin.next": "Next", "admin.pageStatus": "Page {page}/{pages} · {total} records", "admin.active": "Active", "admin.inactive": "Inactive", "admin.noSession": "No session",
    "device.eyebrow": "Device data", "device.heading": "Device, measurement session, and data freshness", "device.latest": "Latest device", "device.session": "Measurement session", "device.freshness": "Data status", "device.currentStatus": "Current status", "device.freshnessNote": "This status reflects when a measurement was received; it does not confirm whether the device is connected or disconnected.", "device.notRecorded": "Not recorded", "device.activeSession": "Measuring · Session #{value}", "device.noActiveSession": "No active session", "device.noSession": "No measurement session", "device.dataReceived": "Device data received", "device.staleData": "No new measurement received for more than 30 seconds", "device.waiting": "Waiting for a new measurement", "device.noEvidence": "No device data yet", "device.serverUnavailable": "Unable to update data from the server",
    "charts.eyebrow": "Measurements over time", "charts.heading": "Measurement charts", "charts.bpm": "Heart rate", "charts.loadingBpm": "Loading BPM chart...", "charts.loadingSpo2": "Loading SpO₂ chart...", "charts.noValidData": "No valid {metric} data available for this chart.", "charts.chartTitle": "{metric} over time", "charts.chartDescription": "{count} valid samples displayed in Vietnam time.", "charts.loadError": "Unable to load chart data. The system will retry automatically.",
    "ai.heading": "AI trend analysis", "ai.notAnalyzed": "Not analyzed", "ai.analyzing": "Analyzing...", "ai.samplesPending": "Insufficient data", "ai.dataEnough": "Enough data", "ai.dataInsufficient": "Insufficient data", "ai.preparing": "Preparing the trend result.", "ai.disclaimer": "AI results provide trend information only and must not be used for medical diagnosis.", "ai.clinicalFooter": "If you feel unwell or are concerned about repeated measurements, consult a healthcare professional for assessment.", "ai.analyzed": "Analyzed", "ai.dataStale": "Data is stale", "ai.insufficient": "Insufficient data", "ai.partial": "Partial result", "ai.resultUnavailable": "Result unavailable", "ai.noTime": "No analysis time available", "ai.unavailable": "Unable to update", "ai.retry": "Please try again later",
    "ai.label.INCREASING": "Increasing", "ai.label.DECREASING": "Decreasing", "ai.label.STABLE": "Relatively stable", "ai.label.FLUCTUATING": "Fluctuating", "ai.label.INSUFFICIENT_DATA": "Insufficient data", "ai.label.UNKNOWN": "Result unavailable",
    "ai.recommendation.INCREASING": "You may rest for a few minutes, then measure again to continue monitoring the trend.", "ai.recommendation.DECREASING": "Stay in a comfortable position, rest, and take the next measurement.", "ai.recommendation.STABLE": "Recent values appear relatively stable. You may continue monitoring.", "ai.recommendation.FLUCTUATING": "The data is fluctuating. Keep the sensor steady and measure again while resting.", "ai.recommendation.INSUFFICIENT_DATA": "More valid measurements are needed before a trend can be analyzed.", "ai.recommendation.STALE_DATA": "The measurement data is outdated. Please take a new measurement to continue trend analysis.", "ai.recommendation.UNKNOWN": "A reliable trend result is not currently available. Please continue monitoring your data.",
    "history.eyebrow": "Personal monitoring", "history.heading": "Measurement history", "history.empty": "No measurements yet", "history.time": "Time", "history.bpm": "Heart rate", "history.type": "Data type", "history.device": "Device", "history.demo": "Demo", "history.real": "Actual", "history.loadError": "Unable to load measurement history. The system will retry automatically.",
    "states.loading": "Loading...", "states.loadingData": "Loading data...", "states.loadingProfile": "Loading profile...", "states.checking": "Checking...", "states.noData": "No data yet", "states.recent": "Recent measurement received", "states.newData": "New data received", "states.measuring": "Measuring", "states.stale": "No new measurement", "states.updateError": "Unable to update", "states.completed": "Completed",
    "registration.passwordShort": "Password must contain at least 8 characters.", "registration.passwordLong": "Password cannot exceed 128 characters.", "registration.passwordWeak": "This password is too common or easy to guess. Choose another password.", "registration.confirmRequired": "Re-enter the password to confirm it.", "registration.passwordMismatch": "The passwords do not match.", "registration.resendAfter": "You can resend in {seconds} seconds.", "registration.canResend": "You can request a new OTP.", "registration.sendingOtp": "Sending OTP...", "registration.otpSent": "The OTP was sent to the linked Telegram account.", "registration.linked": "Telegram linked. The OTP will be sent to your private chat with the Bot.", "registration.creatingLink": "Creating link...", "registration.linkShortLived": "The link is short-lived and can be used only once.", "registration.verifying": "Verifying...", "registration.attemptsRemaining": "{count} attempts remaining.", "registration.creatingRequest": "Creating request...",
    "errors.generic": "An error occurred.", "errors.invalid_credentials": "The username or password is incorrect.", "errors.authentication_required": "Your sign-in session has expired.", "errors.forbidden": "You are not allowed to perform this action.", "errors.too_many_requests": "Too many requests. Please try again later.", "errors.invalid_username": "The username is invalid.", "errors.invalid_email": "The email address is invalid.", "errors.invalid_password": "The password does not meet the security requirements.", "errors.passwords_do_not_match": "The password confirmation does not match.", "errors.username_unavailable": "This username is unavailable.", "errors.email_unavailable": "This email address is already in use or pending verification.", "errors.registration_not_found": "The registration request was not found.", "errors.registration_expired": "The registration request expired. Please register again.", "errors.telegram_not_configured": "Telegram linking is not configured.", "errors.telegram_link_invalid": "The Telegram link is invalid or has already been used.", "errors.telegram_identity_already_linked": "This Telegram account is already linked.", "errors.telegram_not_linked": "Link Telegram before requesting an OTP.", "errors.otp_not_configured": "The OTP service is not configured.", "errors.otp_resend_cooldown": "Please wait before resending the OTP.", "errors.otp_send_limit_reached": "The OTP send limit has been reached.", "errors.telegram_delivery_failed": "Unable to send the OTP through Telegram. Please try again later.", "errors.email_delivery_failed": "Unable to send the OTP by email. Please try again later.", "errors.email_not_configured": "The registration request has no valid email address.", "errors.invalid_otp_format": "The OTP must contain exactly 6 digits.", "errors.invalid_otp": "The OTP is incorrect.", "errors.otp_expired": "The OTP expired. Please request a new one.", "errors.otp_locked": "The OTP was locked after too many incorrect attempts.", "errors.otp_not_sent": "The OTP has not been sent.", "errors.otp_already_used": "This OTP has already been used.", "errors.registration_conflict": "The account cannot be activated because it is already in use.", "errors.registration_not_pending": "This registration request is no longer pending.", "errors.patient_code_already_exists": "This patient code already exists.", "errors.patient_already_has_account": "This profile already has an account.", "errors.username_or_patient_already_linked": "The username already exists or the profile is already linked.", "errors.measurement_session_already_active": "A measurement session is already active.", "errors.session_switch_guard_active": "Please wait for the session-switch protection period to end.", "errors.no_active_measurement_session": "No measurement session is active.", "errors.health_profile_unavailable": "No internal health profile is associated with this account.", "errors.ai_unavailable": "AI trend analysis is currently unavailable.", "errors.retryAfter": "Please try again in {seconds} seconds."
  }
};
let currentLanguage = (() => { try { const saved = localStorage.getItem(LANGUAGE_STORAGE_KEY); return SUPPORTED_LANGUAGES.has(saved) ? saved : "vi"; } catch { return "vi"; } })();
const languageRefreshers = new Set();

function t(key, values = {}) {
  const template = translations[currentLanguage]?.[key] ?? translations.vi[key] ?? key;
  return Object.entries(values).reduce((text, [name, value]) => text.replaceAll(`{${name}}`, String(value)), template);
}

function applyStaticTranslations() {
  document.documentElement.lang = currentLanguage;
  if (document.body.dataset.titleKey) document.title = t(document.body.dataset.titleKey);
  document.querySelectorAll("[data-i18n]").forEach((element) => { element.textContent = t(element.dataset.i18n); });
  document.querySelectorAll("[data-i18n-aria-label]").forEach((element) => { element.setAttribute("aria-label", t(element.dataset.i18nAriaLabel)); });
  document.querySelectorAll("[data-language]").forEach((button) => { const active = button.dataset.language === currentLanguage; button.classList.toggle("is-active", active); button.setAttribute("aria-pressed", String(active)); });
}

function setLanguage(language) {
  currentLanguage = SUPPORTED_LANGUAGES.has(language) ? language : "vi";
  try { localStorage.setItem(LANGUAGE_STORAGE_KEY, currentLanguage); } catch { /* Storage may be unavailable. */ }
  applyStaticTranslations();
  languageRefreshers.forEach((refresh) => refresh());
}

function initLanguageSwitcher() {
  applyStaticTranslations();
  document.querySelectorAll("[data-language]").forEach((button) => button.addEventListener("click", () => setLanguage(button.dataset.language)));
}

function initDashboardNavigation() {
  const links = [...document.querySelectorAll(".sidebar-link[href^='#']")];
  if (!links.length) return;
  const activate = (link) => links.forEach((item) => item.classList.toggle("is-active", item === link));
  const stickyOffset = () => {
    const stickyElements = [document.querySelector(".dashboard-header")];
    if (window.matchMedia("(max-width: 860px)").matches) {
      stickyElements.push(document.querySelector(".dashboard-sidebar"));
    }
    return stickyElements.reduce((offset, element) => {
      if (!element || !["sticky", "fixed"].includes(getComputedStyle(element).position)) return offset;
      return Math.max(offset, element.getBoundingClientRect().bottom);
    }, 0);
  };
  const scrollToTarget = (target) => {
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const top = target.getBoundingClientRect().top + window.scrollY - stickyOffset() - 16;
    window.scrollTo({ top: Math.max(0, top), behavior: reducedMotion ? "auto" : "smooth" });
  };
  const navigationLinks = [...links, ...document.querySelectorAll(".sidebar-brand[href='#overview']")];
  navigationLinks.forEach((link) => link.addEventListener("click", (event) => {
    const target = document.querySelector(link.getAttribute("href"));
    if (!target) return;
    event.preventDefault();
    const matchingLink = links.find((item) => item.getAttribute("href") === link.getAttribute("href"));
    if (matchingLink) activate(matchingLink);
    scrollToTarget(target);
  }));
  if (!("IntersectionObserver" in window)) return;
  const sections = links.map((link) => document.querySelector(link.getAttribute("href"))).filter(Boolean);
  const observer = new IntersectionObserver((entries) => {
    const visible = entries.filter((entry) => entry.isIntersecting).sort((left, right) => right.intersectionRatio - left.intersectionRatio)[0];
    if (!visible) return;
    const matchingLink = links.find((link) => link.getAttribute("href") === `#${visible.target.id}`);
    if (matchingLink) activate(matchingLink);
  }, { rootMargin: "-24% 0px -58% 0px", threshold: [0, 0.15, 0.5] });
  sections.forEach((section) => observer.observe(section));
  window.addEventListener("pagehide", () => observer.disconnect(), { once: true });
}
const COMMON_PASSWORDS = new Set([
  "12345678", "123456789", "1234567890", "abcdefgh", "abc12345",
  "admin123", "dragon123", "football", "iloveyou", "letmein",
  "matkhau", "matkhau123", "monkey123", "password", "password1",
  "password123", "qwerty123", "qwertyuiop", "welcome", "welcome123",
]);

const errorMessages = {
  invalid_credentials: "Tên đăng nhập hoặc mật khẩu không đúng.",
  authentication_required: "Phiên đăng nhập đã hết hạn.",
  forbidden: "Bạn không có quyền thực hiện thao tác này.",
  too_many_requests: "Bạn đã gửi quá nhiều yêu cầu. Vui lòng thử lại sau.",
  invalid_username: "Tên đăng nhập phải có 3–50 ký tự và chỉ gồm chữ, số, dấu chấm, gạch dưới hoặc gạch ngang.",
  invalid_email: "Địa chỉ Email không hợp lệ.",
  invalid_password: "Mật khẩu phải có 8–128 ký tự và không được là mật khẩu phổ biến hoặc quá dễ đoán.",
  passwords_do_not_match: "Mật khẩu xác nhận không khớp.",
  username_unavailable: "Tên đăng nhập không khả dụng.",
  email_unavailable: "Địa chỉ Email này đã được sử dụng hoặc đang chờ xác thực.",
  registration_not_found: "Không tìm thấy yêu cầu đăng ký.",
  registration_expired: "Yêu cầu đăng ký đã hết hạn. Vui lòng đăng ký lại.",
  telegram_not_configured: "Liên kết Telegram chưa được cấu hình.",
  telegram_link_invalid: "Liên kết Telegram không hợp lệ hoặc đã được sử dụng.",
  telegram_identity_already_linked: "Tài khoản Telegram này đã được liên kết.",
  telegram_not_linked: "Bạn cần liên kết Telegram trước khi nhận OTP.",
  otp_not_configured: "Dịch vụ OTP chưa được cấu hình.",
  otp_resend_cooldown: "Vui lòng chờ trước khi gửi lại OTP.",
  otp_send_limit_reached: "Bạn đã đạt giới hạn gửi OTP cho yêu cầu đăng ký này.",
  telegram_delivery_failed: "Không thể gửi OTP qua Telegram. Vui lòng thử lại sau.",
  email_delivery_failed: "Không thể gửi OTP qua Email. Vui lòng thử lại sau.",
  email_not_configured: "Yêu cầu đăng ký không có địa chỉ Email hợp lệ.",
  invalid_otp_format: "OTP phải gồm đúng 6 chữ số.",
  invalid_otp: "Mã OTP không đúng.",
  otp_expired: "Mã OTP đã hết hạn. Vui lòng gửi lại mã mới.",
  otp_locked: "Mã OTP đã bị khóa do nhập sai quá số lần cho phép.",
  otp_not_sent: "OTP chưa được gửi.",
  otp_already_used: "OTP này đã được sử dụng.",
  registration_conflict: "Không thể kích hoạt do Username hoặc tài khoản Telegram đã được sử dụng.",
  registration_not_pending: "Yêu cầu đăng ký không còn ở trạng thái chờ.",
  patient_code_already_exists: "Mã bệnh nhân đã tồn tại.",
  patient_already_has_account: "Hồ sơ này đã có tài khoản.",
  username_or_patient_already_linked: "Tên đăng nhập đã tồn tại hoặc hồ sơ đã được liên kết.",
  measurement_session_already_active: "Đang có một phiên đo hoạt động.",
  session_switch_guard_active: "Vui lòng chờ hết khoảng bảo vệ trước khi bắt đầu phiên mới.",
  no_active_measurement_session: "Chưa có phiên đo hoạt động.",
  health_profile_unavailable: "Tài khoản chưa có hồ sơ sức khỏe nội bộ.",
  ai_unavailable: "Dịch vụ phân tích AI hiện chưa sẵn sàng.",
};

const aiTrendLabels = {
  INCREASING: "Xu hướng tăng",
  DECREASING: "Xu hướng giảm",
  STABLE: "Tương đối ổn định",
  FLUCTUATING: "Dao động",
  INSUFFICIENT_DATA: "Chưa đủ dữ liệu",
};

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function formatVietnamTime(value, includeSeconds = false) {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  return new Intl.DateTimeFormat("vi-VN", {
    timeZone: "Asia/Ho_Chi_Minh",
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: includeSeconds ? "2-digit" : undefined,
    hour12: false,
  }).format(parsed);
}

function vietnamDateTimeParts(value) {
  if (!value) return "—";
  const parsed = new Date(value);
  if (Number.isNaN(parsed.getTime())) return "—";
  return Object.fromEntries(
    new Intl.DateTimeFormat("vi-VN", {
      timeZone: "Asia/Ho_Chi_Minh",
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
      hourCycle: "h23",
    }).formatToParts(parsed).filter((part) => part.type !== "literal").map((part) => [part.type, part.value]),
  );
}

function formatVietnamMeasurementDateTime(value) {
  const parts = vietnamDateTimeParts(value);
  if (parts === "—") return parts;
  return `${parts.day}/${parts.month}/${parts.year} ${parts.hour}:${parts.minute}:${parts.second}`;
}

function formatVietnamChartTime(value) {
  const parts = vietnamDateTimeParts(value);
  return parts === "—" ? parts : `${parts.hour}:${parts.minute}`;
}

function formatVietnamChartTooltipTime(value) {
  const parts = vietnamDateTimeParts(value);
  return parts === "—" ? parts : `${parts.day}/${parts.month}/${parts.year} ${parts.hour}:${parts.minute}`;
}

function formatValue(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return Number.isInteger(number) ? String(number) : number.toFixed(1);
}

async function getCsrfToken() {
  const response = await fetch("/api/auth/csrf", { credentials: "same-origin" });
  const data = await response.json();
  csrfToken = data.csrf_token;
  return csrfToken;
}

async function apiFetch(path, { method = "GET", data, retryCsrf = true, signal } = {}) {
  const upperMethod = method.toUpperCase();
  const mutating = !["GET", "HEAD", "OPTIONS"].includes(upperMethod);
  const headers = { Accept: "application/json" };
  if (mutating) {
    if (!csrfToken) await getCsrfToken();
    headers["X-CSRFToken"] = csrfToken;
    headers["Content-Type"] = "application/json";
  }

  const response = await fetch(path, {
    method: upperMethod,
    headers,
    credentials: "same-origin",
    body: data === undefined ? undefined : JSON.stringify(data),
    signal,
  });
  const payload = await response.json().catch(() => ({}));
  if (response.status === 429 && payload.retry_after_seconds === undefined) {
    const retryAfter = response.headers.get("Retry-After");
    if (retryAfter) {
      const numericSeconds = Number(retryAfter);
      const seconds = Number.isFinite(numericSeconds)
        ? Math.ceil(numericSeconds)
        : Math.ceil((new Date(retryAfter).getTime() - Date.now()) / 1000);
      if (Number.isFinite(seconds) && seconds > 0) payload.retry_after_seconds = seconds;
    }
  }

  if (response.status === 400 && payload.error === "csrf_failed" && retryCsrf) {
    csrfToken = null;
    return apiFetch(path, { method, data, retryCsrf: false, signal });
  }
  if (!response.ok) {
    if (response.status === 401 && page !== "login") {
      window.location.assign("/login");
    }
    let message = translations[currentLanguage]?.[`errors.${payload.error}`] || t("errors.generic");
    if (response.status === 429 && payload.retry_after_seconds) {
      message += ` ${t("errors.retryAfter", { seconds: payload.retry_after_seconds })}`;
    }
    const error = new Error(message);
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

function stopPolling() {
  pollingActive = false;
  clearTimeout(pollTimer);
  pollingController?.abort();
}

function beginPolling(task) {
  pollingActive = true;
  const run = async () => {
    if (!pollingActive || document.hidden || pollInFlight) return;
    pollInFlight = true;
    pollingController = new AbortController();
    try {
      await task(pollingController.signal);
    } catch (error) {
      if (error.name !== "AbortError") console.error("Polling failed:", error);
    } finally {
      pollInFlight = false;
      pollingController = null;
      if (pollingActive && !document.hidden) pollTimer = setTimeout(run, POLL_INTERVAL_MS);
    }
  };

  document.addEventListener("visibilitychange", () => {
    clearTimeout(pollTimer);
    if (document.hidden) {
      pollingController?.abort();
    } else if (pollingActive && !pollInFlight) {
      run();
    }
  });
  window.addEventListener("pagehide", stopPolling, { once: true });
  run();
}

function showToast(message, type = "success") {
  const toast = document.getElementById("toast");
  if (!toast) return;
  toast.textContent = message;
  toast.className = `toast ${type}`;
  toast.hidden = false;
  clearTimeout(showToast.timer);
  showToast.timer = setTimeout(() => { toast.hidden = true; }, 3800);
}

function setBusy(button, busy, label) {
  if (!button) return;
  if (busy) {
    button.dataset.originalText = button.textContent;
    button.textContent = label || t("actions.processing");
  } else if (button.dataset.originalText) {
    button.textContent = button.dataset.originalText;
  }
  button.disabled = busy;
}

async function logout() {
  stopPolling();
  const buttons = document.querySelectorAll(".logout-button");
  buttons.forEach((button) => setBusy(button, true, t("actions.loggingOut")));
  try {
    await apiFetch("/api/auth/logout", { method: "POST", data: {} });
    window.location.assign("/login");
  } catch (error) {
    showToast(error.message, "error");
    buttons.forEach((button) => setBusy(button, false));
  }
}

function initClock() {
  const target = document.getElementById("current-time");
  if (!target) return;
  const update = () => {
    target.textContent = `${formatVietnamTime(new Date().toISOString(), true)} · ${currentLanguage === "en" ? "Vietnam time" : "Giờ Việt Nam"}`;
  };
  update();
  setInterval(update, 1000);
}

function initLogin() {
  const form = document.getElementById("login-form");
  const errorBox = document.getElementById("login-error");
  const passwordState = document.getElementById("login-password-state");
  const adminOtpState = document.getElementById("admin-otp-state");
  const adminOtpForm = document.getElementById("admin-otp-form");
  const adminOtpError = document.getElementById("admin-otp-error");
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    errorBox.hidden = true;
    const button = form.querySelector("button[type='submit']");
    setBusy(button, true, t("actions.authenticating"));
    try {
      const result = await apiFetch("/api/auth/login", {
        method: "POST",
        data: {
          username: form.username.value.trim(),
          password: form.password.value,
        },
      });
      if (result.status === "admin_otp_required") {
        // The password step rotates the anonymous session. The OTP request
        // must fetch a CSRF token bound to that new session.
        csrfToken = null;
        form.reset();
        passwordState.hidden = true;
        adminOtpState.hidden = false;
        adminOtpForm.otp.focus();
        return;
      }
      window.location.assign("/dashboard");
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      setBusy(button, false);
    }
  });

  adminOtpForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    adminOtpError.hidden = true;
    const button = adminOtpForm.querySelector("button[type='submit']");
    setBusy(button, true, t("registration.verifying"));
    try {
      await apiFetch("/api/auth/admin-otp/verify", {
        method: "POST",
        data: { otp: adminOtpForm.otp.value.trim() },
      });
      window.location.assign("/admin");
    } catch (error) {
      adminOtpError.textContent = error.payload?.attempts_remaining !== undefined
        ? `${error.message} ${t("registration.attemptsRemaining", { count: error.payload.attempts_remaining })}`
        : error.message;
      adminOtpError.hidden = false;
      setBusy(button, false);
    }
  });
}

function registrationPasswordError(username, password, confirmation) {
  if (password.length < 8) return t("registration.passwordShort");
  if (password.length > 128) return t("registration.passwordLong");
  const normalized = password.toLocaleLowerCase("en-US");
  const stripped = normalized.trim();
  const normalizedUsername = username.toLocaleLowerCase("en-US");
  const oneRepeatedCharacter = stripped.length > 0 && new Set(stripped).size <= 1;
  const usernameVariants = new Set([
    normalizedUsername,
    `${normalizedUsername}123`,
    `${normalizedUsername}1234`,
    `${normalizedUsername}@123`,
  ]);
  if (COMMON_PASSWORDS.has(stripped) || oneRepeatedCharacter || usernameVariants.has(stripped)) {
    return t("registration.passwordWeak");
  }
  if (!confirmation) return t("registration.confirmRequired");
  if (password !== confirmation) return t("registration.passwordMismatch");
  return null;
}

function initRegistration() {
  const form = document.getElementById("registration-form");
  const errorBox = document.getElementById("registration-error");
  const formState = document.getElementById("registration-form-state");
  const pendingState = document.getElementById("registration-pending-state");
  const linkButton = document.getElementById("telegram-link-button");
  const linkStatus = document.getElementById("telegram-link-status");
  const otpState = document.getElementById("otp-state");
  const otpForm = document.getElementById("otp-form");
  const otpError = document.getElementById("otp-error");
  const resendButton = document.getElementById("otp-resend-button");
  const resendStatus = document.getElementById("otp-resend-status");
  const activatedState = document.getElementById("registration-activated-state");
  const legacyRegistrationId = sessionStorage.getItem("healthMonitorRegistrationId");
  if (legacyRegistrationId) {
    sessionStorage.removeItem(`healthMonitorOtpIssued:${legacyRegistrationId}`);
    sessionStorage.removeItem("healthMonitorRegistrationId");
  }
  let registrationId = null;
  let statusTimer = null;
  let resendTimer = null;
  let otpSendInFlight = false;
  let statusCheckInFlight = false;
  let statusCheckQueued = false;
  let telegramLinked = false;
  let registrationFlowActive = Boolean(registrationId);
  let otpAutoSendAttempted = registrationId
    ? Boolean(sessionStorage.getItem(`healthMonitorOtpIssued:${registrationId}`))
    : false;
  let resendAvailableAt = null;

  const showPasswordValidation = () => {
    const message = registrationPasswordError(
      form.username.value.trim(),
      form.password.value,
      form.password_confirmation.value,
    );
    errorBox.textContent = message || "";
    errorBox.hidden = !message;
    return message;
  };

  form.password.addEventListener("input", showPasswordValidation);
  form.password_confirmation.addEventListener("input", showPasswordValidation);
  form.username.addEventListener("input", () => {
    if (form.password.value) showPasswordValidation();
  });

  const renderPending = () => {
    pendingState.dataset.registrationId = registrationId;
    formState.hidden = true;
    pendingState.hidden = false;
  };

  const stopStatusPolling = () => {
    clearTimeout(statusTimer);
    statusTimer = null;
  };

  const scheduleStatusPolling = (delay = POLL_INTERVAL_MS) => {
    stopStatusPolling();
    if (!registrationFlowActive || telegramLinked || !registrationId) return;
    statusTimer = setTimeout(requestTelegramStatusCheck, delay);
  };

  const startResendCountdown = (availableAt) => {
    clearTimeout(resendTimer);
    resendAvailableAt = availableAt;
    const update = () => {
      const seconds = Math.max(0, Math.ceil((new Date(availableAt).getTime() - Date.now()) / 1000));
      resendButton.disabled = seconds > 0;
      resendStatus.textContent = seconds > 0 ? t("registration.resendAfter", { seconds }) : t("registration.canResend");
      if (seconds > 0) {
        resendTimer = setTimeout(update, 1000);
      } else {
        resendAvailableAt = null;
      }
    };
    update();
  };

  const sendOtp = async () => {
    if (!registrationId || otpSendInFlight) return;
    otpSendInFlight = true;
    setBusy(resendButton, true, t("registration.sendingOtp"));
    otpError.hidden = true;
    try {
      const result = await apiFetch(
        `/api/auth/registration/${encodeURIComponent(registrationId)}/otp/send`,
        { method: "POST", data: {} },
      );
      sessionStorage.setItem(`healthMonitorOtpIssued:${registrationId}`, "1");
      resendStatus.textContent = t("registration.otpSent");
      setBusy(resendButton, false);
      startResendCountdown(result.resend_available_at);
    } catch (error) {
      otpError.textContent = error.message;
      otpError.hidden = false;
      if (error.payload?.retry_after_seconds) {
        setBusy(resendButton, false);
        startResendCountdown(new Date(Date.now() + error.payload.retry_after_seconds * 1000).toISOString());
      } else {
        setBusy(resendButton, false);
      }
    } finally {
      otpSendInFlight = false;
    }
  };

  const requestTelegramStatusCheck = () => {
    if (
      !registrationFlowActive
      || telegramLinked
      || !registrationId
      || document.visibilityState === "hidden"
    ) return;
    if (statusCheckInFlight) {
      statusCheckQueued = true;
      return;
    }
    void loadTelegramStatus();
  };

  const loadTelegramStatus = async () => {
    if (!registrationFlowActive || telegramLinked || !registrationId) return;
    statusCheckInFlight = true;
    stopStatusPolling();
    try {
      const result = await apiFetch(
        `/api/auth/registration/${encodeURIComponent(registrationId)}/telegram-status`,
      );
      if (result.linked) {
        telegramLinked = true;
        statusCheckQueued = false;
        linkStatus.textContent = t("registration.linked");
        linkStatus.className = "form-success";
        linkButton.hidden = true;
        otpState.hidden = false;
        stopStatusPolling();
        if (
          !otpAutoSendAttempted
          && !sessionStorage.getItem(`healthMonitorOtpIssued:${registrationId}`)
        ) {
          otpAutoSendAttempted = true;
          void sendOtp();
        }
        return;
      }
      scheduleStatusPolling();
    } catch (error) {
      linkStatus.textContent = error.message;
      linkStatus.className = "form-error";
      if (["registration_expired", "registration_not_found"].includes(error.payload?.error)) {
        sessionStorage.removeItem("healthMonitorRegistrationId");
        linkButton.disabled = true;
        stopRegistrationLifecycle();
      } else {
        scheduleStatusPolling(POLL_INTERVAL_MS * 2);
      }
    } finally {
      statusCheckInFlight = false;
      const runQueuedCheck = statusCheckQueued
        && registrationFlowActive
        && !telegramLinked
        && document.visibilityState !== "hidden";
      statusCheckQueued = false;
      if (runQueuedCheck) queueMicrotask(requestTelegramStatusCheck);
    }
  };

  const handleRegistrationPageActive = () => {
    if (!registrationFlowActive) return;
    if (resendAvailableAt) startResendCountdown(resendAvailableAt);
    requestTelegramStatusCheck();
  };

  const handleRegistrationVisibility = () => {
    if (document.visibilityState === "visible") handleRegistrationPageActive();
  };

  const handleRegistrationPageHide = () => {
    stopStatusPolling();
    clearTimeout(resendTimer);
  };

  const stopRegistrationLifecycle = () => {
    registrationFlowActive = false;
    statusCheckQueued = false;
    stopStatusPolling();
    clearTimeout(resendTimer);
    resendAvailableAt = null;
    document.removeEventListener("visibilitychange", handleRegistrationVisibility);
    window.removeEventListener("focus", handleRegistrationPageActive);
    window.removeEventListener("pageshow", handleRegistrationPageActive);
    window.removeEventListener("pagehide", handleRegistrationPageHide);
  };

  document.addEventListener("visibilitychange", handleRegistrationVisibility);
  window.addEventListener("focus", handleRegistrationPageActive);
  window.addEventListener("pageshow", handleRegistrationPageActive);
  window.addEventListener("pagehide", handleRegistrationPageHide);

  linkButton.addEventListener("click", async () => {
    if (!registrationId) return;
    setBusy(linkButton, true, t("registration.creatingLink"));
    try {
      const result = await apiFetch(
        `/api/auth/registration/${encodeURIComponent(registrationId)}/telegram-link`,
        { method: "POST", data: {} },
      );
      if (result.linked) {
        requestTelegramStatusCheck();
        return;
      }
      linkStatus.textContent = t("registration.linkShortLived");
      window.location.assign(result.deep_link);
    } catch (error) {
      linkStatus.textContent = error.message;
      linkStatus.className = "form-error";
      setBusy(linkButton, false);
    }
  });

  resendButton.addEventListener("click", sendOtp);

  otpForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    otpError.hidden = true;
    const button = otpForm.querySelector("button[type='submit']");
    setBusy(button, true, t("registration.verifying"));
    try {
      await apiFetch(
        `/api/auth/registration/${encodeURIComponent(registrationId)}/otp/verify`,
        { method: "POST", data: { otp: otpForm.otp.value.trim() } },
      );
      stopRegistrationLifecycle();
      sessionStorage.removeItem(`healthMonitorOtpIssued:${registrationId}`);
      sessionStorage.removeItem("healthMonitorRegistrationId");
      registrationId = null;
      pendingState.hidden = true;
      activatedState.hidden = false;
    } catch (error) {
      otpError.textContent = error.payload?.attempts_remaining !== undefined
        ? `${error.message} ${t("registration.attemptsRemaining", { count: error.payload.attempts_remaining })}`
        : error.message;
      otpError.hidden = false;
      setBusy(button, false);
    }
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (showPasswordValidation()) return;
    errorBox.hidden = true;
    const button = form.querySelector("button[type='submit']");
    setBusy(button, true, t("registration.creatingRequest"));
    try {
      const result = await apiFetch("/api/auth/register", {
        method: "POST",
        data: {
          username: form.username.value.trim(),
          password: form.password.value,
          password_confirmation: form.password_confirmation.value,
        },
      });
      form.reset();
      if (result.status === "account_created") {
        stopRegistrationLifecycle();
        formState.hidden = true;
        pendingState.hidden = true;
        activatedState.hidden = false;
        return;
      }
      registrationId = result.registration_id;
      registrationFlowActive = true;
      telegramLinked = false;
      otpAutoSendAttempted = false;
      sessionStorage.setItem("healthMonitorRegistrationId", registrationId);
      sessionStorage.removeItem(`healthMonitorOtpIssued:${registrationId}`);
      renderPending();
      requestTelegramStatusCheck();
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      setBusy(button, false);
    }
  });

  if (registrationId) {
    renderPending();
    requestTelegramStatusCheck();
  }
  languageRefreshers.add(() => {
    if (form.password.value || form.password_confirmation.value) showPasswordValidation();
    if (resendAvailableAt) startResendCountdown(resendAvailableAt);
    if (telegramLinked) linkStatus.textContent = t("registration.linked");
  });
}

function patientOption(patient) {
  return `<option value="${patient.id}">${escapeHtml(patient.patient_code)} · ${escapeHtml(patient.full_name)}</option>`;
}

function fillPatientSelect(select, list, placeholder) {
  const oldValue = select.value;
  select.innerHTML = `<option value="">${placeholder}</option>${list.map(patientOption).join("")}`;
  if (list.some((patient) => String(patient.id) === oldValue)) select.value = oldValue;
}

function renderPatientList() {
  const body = document.getElementById("patient-table-body");
  document.getElementById("patient-count").textContent = patients.length;
  document.getElementById("account-count").textContent = patients.filter((patient) => patient.account_id !== null).length;
  document.getElementById("patient-list-status").textContent = `${patients.length} hồ sơ`;

  if (!patients.length) {
    body.innerHTML = '<tr><td colspan="5" class="empty-cell">Chưa có hồ sơ bệnh nhân.</td></tr>';
  } else {
    body.innerHTML = patients.map((patient) => `
      <tr>
        <td><strong>${escapeHtml(patient.patient_code)}</strong></td>
        <td>${escapeHtml(patient.full_name)}</td>
        <td>${patient.date_of_birth ? escapeHtml(patient.date_of_birth) : "—"}</td>
        <td>${patient.phone ? escapeHtml(patient.phone) : "—"}</td>
        <td><span class="account-state ${patient.account_id === null ? "missing" : ""}">${patient.account_id === null ? "Chưa cấp" : "Đã liên kết"}</span></td>
      </tr>`).join("");
  }

  fillPatientSelect(document.getElementById("session-patient-id"), patients, "Chọn hồ sơ cần đo");
  fillPatientSelect(document.getElementById("history-patient-id"), patients, "Chọn bệnh nhân");
  fillPatientSelect(
    document.getElementById("account-patient-id"),
    patients.filter((patient) => patient.account_id === null),
    "Chọn bệnh nhân",
  );
}

async function loadPatients() {
  patients = await apiFetch("/api/admin/patients");
  renderPatientList();
}

function renderActiveSession() {
  const badge = document.getElementById("active-session-badge");
  const detail = document.getElementById("active-session-detail");
  const summary = document.getElementById("session-summary");
  const summaryDetail = document.getElementById("session-summary-detail");
  const startButton = document.getElementById("start-session-button");
  const endButton = document.getElementById("end-session-button");

  if (!activeSession) {
    badge.textContent = "Chưa có phiên";
    badge.className = "badge neutral";
    detail.textContent = "ESP32 chưa được gán cho bệnh nhân.";
    summary.textContent = "Chưa hoạt động";
    summaryDetail.textContent = "Sẵn sàng bắt đầu phiên mới";
    startButton.disabled = false;
    endButton.disabled = true;
    return;
  }
  badge.textContent = "Đang đo";
  badge.className = "badge active";
  detail.innerHTML = `<strong>${escapeHtml(activeSession.full_name)}</strong> (${escapeHtml(activeSession.patient_code)}) · ${escapeHtml(activeSession.device_id)} · Bắt đầu ${formatVietnamTime(activeSession.started_at)}`;
  summary.textContent = "Đang đo";
  summaryDetail.textContent = `${activeSession.patient_code} · ${activeSession.full_name}`;
  startButton.disabled = true;
  endButton.disabled = false;
}

async function loadActiveSession(signal) {
  activeSession = await apiFetch("/api/admin/measurement-sessions/active", { signal });
  renderActiveSession();
}

function monitoringState(snapshot, isNew) {
  if (!snapshot?.latest) return { label: t("states.noData"), className: "no-data" };
  const age = Date.now() - new Date(snapshot.latest.received_at).getTime();
  if (!Number.isFinite(age) || age > STALE_AFTER_MS) {
    return { label: t("states.stale"), className: "stale" };
  }
  if (isNew) return { label: t("states.newData"), className: "new-data" };
  if (snapshot.active_session) return { label: t("states.measuring"), className: "measuring" };
  return { label: t("states.recent"), className: "new-data" };
}

function setLiveStatus(element, state) {
  element.textContent = state.label;
  element.className = `live-status ${state.className}`;
}

function resetAdminMonitoring() {
  setLiveStatus(document.getElementById("admin-live-status"), { label: "Chưa có dữ liệu", className: "no-data" });
  document.getElementById("admin-live-bpm").textContent = "—";
  document.getElementById("admin-live-spo2").textContent = "—";
  document.getElementById("admin-live-time").textContent = "—";
}

async function loadAdminMonitoring(signal) {
  const patientId = document.getElementById("history-patient-id").value;
  if (!patientId) {
    adminLastMeasurementId = undefined;
    resetAdminMonitoring();
    return;
  }
  const snapshot = await apiFetch(`/api/admin/patients/${patientId}/monitoring`, { signal });
  const latest = snapshot.latest;
  const isNew = latest !== null && adminLastMeasurementId !== undefined && latest.id !== adminLastMeasurementId;
  if (latest) {
    document.getElementById("admin-live-bpm").textContent = `${formatValue(latest.bpm)} BPM`;
    document.getElementById("admin-live-spo2").textContent = `${formatValue(latest.spo2)}%`;
    document.getElementById("admin-live-time").textContent = formatVietnamTime(latest.received_at, true);
    if (isNew) await loadAdminHistory(signal);
    adminLastMeasurementId = latest.id;
  } else {
    document.getElementById("admin-live-bpm").textContent = "—";
    document.getElementById("admin-live-spo2").textContent = "—";
    document.getElementById("admin-live-time").textContent = "—";
    adminLastMeasurementId = null;
  }
  setLiveStatus(document.getElementById("admin-live-status"), monitoringState(snapshot, isNew));
}

function measurementRows(items, { includeDevice = false } = {}) {
  return items.map((item) => `
    <tr>
      <td><time datetime="${escapeHtml(item.received_at)}">${formatVietnamMeasurementDateTime(item.received_at)}</time></td>
      <td><strong>${formatValue(item.bpm)}</strong> BPM</td>
      <td><strong>${formatValue(item.spo2)}</strong>%</td>
      <td><span class="data-badge ${item.demo ? "demo" : "real"}">${item.demo ? t("history.demo") : t("history.real")}</span></td>
      ${includeDevice ? `<td>${escapeHtml(item.device_id)}</td>` : ""}
    </tr>`).join("");
}

const SVG_NAMESPACE = "http://www.w3.org/2000/svg";

function svgElement(name, attributes = {}, text = null) {
  const element = document.createElementNS(SVG_NAMESPACE, name);
  Object.entries(attributes).forEach(([key, value]) => element.setAttribute(key, String(value)));
  if (text !== null) element.textContent = text;
  return element;
}

function measurementSeries(items, metric) {
  const ordered = items
    .map((item) => ({
      value: Number(item?.[metric]),
      time: new Date(item?.received_at).getTime(),
      timestamp: item?.received_at,
    }))
    .filter((point) => Number.isFinite(point.value) && Number.isFinite(point.time))
    .filter((point) => metric === "bpm"
      ? point.value > 0 && point.value < 300
      : point.value >= 0 && point.value <= 100)
    .sort((left, right) => left.time - right.time);
  if (ordered.length <= MAX_CHART_DISPLAY_POINTS) return ordered;
  return Array.from({ length: MAX_CHART_DISPLAY_POINTS }, (_value, index) => {
    const sourceIndex = Math.round(
      (index * (ordered.length - 1)) / (MAX_CHART_DISPLAY_POINTS - 1),
    );
    return ordered[sourceIndex];
  });
}

function renderLineChart(metric, items, { color, unit, title }) {
  const svg = document.getElementById(`${metric}-chart`);
  const empty = document.getElementById(`${metric}-chart-empty`);
  const points = measurementSeries(items, metric);

  if (!points.length) {
    svg.replaceChildren();
    svg.setAttribute("hidden", "");
    empty.textContent = t("charts.noValidData", { metric: title });
    empty.hidden = false;
    return;
  }

  const width = 640;
  const height = 260;
  const padding = { left: 54, right: 18, top: 22, bottom: 42 };
  const plotWidth = width - padding.left - padding.right;
  const plotHeight = height - padding.top - padding.bottom;
  const values = points.map((point) => point.value);
  const rawMinimum = Math.min(...values);
  const rawMaximum = Math.max(...values);
  const minimumPadding = metric === "bpm" ? 2 : 0.5;
  const valuePadding = Math.max((rawMaximum - rawMinimum) * 0.15, minimumPadding);
  const minimum = metric === "spo2" ? Math.max(0, rawMinimum - valuePadding) : rawMinimum - valuePadding;
  const maximum = metric === "spo2" ? Math.min(100, rawMaximum + valuePadding) : rawMaximum + valuePadding;
  const span = maximum - minimum || minimumPadding * 2;
  const xForIndex = (index) => padding.left + (points.length === 1 ? plotWidth / 2 : (index / (points.length - 1)) * plotWidth);
  const yForValue = (value) => padding.top + ((maximum - value) / span) * plotHeight;

  svg.replaceChildren();
  svg.append(
    svgElement("title", { id: `${metric}-chart-title` }, t("charts.chartTitle", { metric: title })),
    svgElement("desc", { id: `${metric}-chart-description` }, t("charts.chartDescription", { count: points.length })),
  );

  for (let index = 0; index <= 4; index += 1) {
    const y = padding.top + (index / 4) * plotHeight;
    const value = maximum - (index / 4) * span;
    svg.append(
      svgElement("line", { x1: padding.left, y1: y, x2: width - padding.right, y2: y, class: "chart-grid-line" }),
      svgElement("text", { x: padding.left - 9, y: y + 4, class: "chart-axis-label", "text-anchor": "end" }, formatValue(value)),
    );
  }

  const pathData = points.map((point, index) => `${index === 0 ? "M" : "L"} ${xForIndex(index).toFixed(2)} ${yForValue(point.value).toFixed(2)}`).join(" ");
  svg.append(svgElement("path", { d: pathData, class: "chart-line", stroke: color }));

  const tickIndexes = [...new Set([0, Math.floor((points.length - 1) / 2), points.length - 1])];
  tickIndexes.forEach((index) => {
    const x = xForIndex(index);
    const anchor = index === 0 ? "start" : index === points.length - 1 ? "end" : "middle";
    svg.append(svgElement("text", {
      x,
      y: height - 14,
      class: "chart-axis-label chart-time-label",
      "text-anchor": anchor,
    }, formatVietnamChartTime(points[index].timestamp)));
  });

  const latestPoint = points[points.length - 1];
  const latestMarker = svgElement("circle", {
    cx: xForIndex(points.length - 1),
    cy: yForValue(latestPoint.value),
    r: 5,
    class: "chart-latest-point",
    fill: color,
  });
  latestMarker.append(svgElement("title", {}, `${formatValue(latestPoint.value)} ${unit} · ${formatVietnamChartTooltipTime(latestPoint.timestamp)}`));
  svg.append(latestMarker);

  svg.removeAttribute("hidden");
  empty.hidden = true;
}

function renderMeasurementCharts(items) {
  renderLineChart("bpm", items, { color: "#c9384a", unit: "BPM", title: t("charts.bpm") });
  renderLineChart("spo2", items, { color: "#1976d2", unit: "%", title: "SpO₂" });
}

function updateChartRangeButtons() {
  document.querySelectorAll("[data-chart-range]").forEach((button) => {
    const active = button.dataset.chartRange === selectedChartRange;
    button.classList.toggle("is-active", active);
    button.setAttribute("aria-pressed", String(active));
  });
  const aiPeriod = document.getElementById("ai-analysis-period");
  if (aiPeriod) aiPeriod.textContent = t(`ai.period.${selectedChartRange}`);
}

async function loadUserChartMeasurements(signal) {
  const requestedRange = selectedChartRange;
  const requestId = ++chartRangeRequestId;
  const items = await apiFetch(
    `/api/measurements?range=${encodeURIComponent(requestedRange)}`,
    { signal },
  );
  if (requestId !== chartRangeRequestId || requestedRange !== selectedChartRange) {
    return null;
  }
  userChartMeasurements = Array.isArray(items)
    ? items.filter((item) => item && typeof item === "object")
    : [];
  renderMeasurementCharts(userChartMeasurements);
  return userChartMeasurements;
}

function initChartRangeFilter() {
  updateChartRangeButtons();
  document.querySelectorAll("[data-chart-range]").forEach((button) => {
    button.addEventListener("click", async () => {
      const nextRange = button.dataset.chartRange;
      if (!new Set(["1h", "24h", "7d"]).has(nextRange) || nextRange === selectedChartRange) return;
      selectedChartRange = nextRange;
      updateChartRangeButtons();
      try {
        await Promise.all([
          loadUserChartMeasurements(),
          loadUserAiTrends(undefined, nextRange),
        ]);
      } catch (error) {
        renderMeasurementLoadError();
        showToast(error.message, "error");
      }
    });
  });
}

function renderMeasurementLoadError() {
  ["bpm", "spo2"].forEach((metric) => {
    const svg = document.getElementById(`${metric}-chart`);
    const empty = document.getElementById(`${metric}-chart-empty`);
    svg.replaceChildren();
    svg.setAttribute("hidden", "");
    empty.textContent = t("charts.loadError");
    empty.hidden = false;
  });
}

async function loadAdminHistory(signal) {
  const patientId = document.getElementById("history-patient-id").value;
  const empty = document.getElementById("admin-history-empty");
  const table = document.getElementById("admin-history-table");
  if (!patientId) {
    empty.textContent = "Chọn bệnh nhân để xem lịch sử đo.";
    empty.hidden = false;
    table.hidden = true;
    return;
  }
  const result = await apiFetch(`/api/admin/patients/${patientId}/measurements?limit=100`, { signal });
  if (!result.measurements.length) {
    empty.textContent = "Chưa có dữ liệu đo";
    empty.hidden = false;
    table.hidden = true;
    return;
  }
  document.getElementById("admin-history-body").innerHTML = measurementRows(result.measurements, { includeDevice: true });
  empty.hidden = true;
  table.hidden = false;
}

function formObject(form) {
  return Object.fromEntries([...new FormData(form).entries()].map(([key, value]) => [key, typeof value === "string" ? value.trim() : value]));
}

function initAdminForms() {
  const patientForm = document.getElementById("patient-form");
  patientForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = patientForm.querySelector("button[type='submit']");
    const data = formObject(patientForm);
    for (const key of ["date_of_birth", "sex", "phone"]) if (!data[key]) data[key] = null;
    setBusy(button, true);
    try {
      await apiFetch("/api/admin/patients", { method: "POST", data });
      patientForm.reset();
      await loadPatients();
      showToast("Đã tạo hồ sơ bệnh nhân.");
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      setBusy(button, false);
    }
  });

  const accountForm = document.getElementById("account-form");
  accountForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = accountForm.querySelector("button[type='submit']");
    const data = formObject(accountForm);
    data.patient_id = Number(data.patient_id);
    setBusy(button, true);
    try {
      await apiFetch("/api/admin/users", { method: "POST", data });
      accountForm.reset();
      await loadPatients();
      showToast("Đã cấp tài khoản bệnh nhân.");
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      setBusy(button, false);
    }
  });

  document.getElementById("start-session-button").addEventListener("click", async (event) => {
    const patientId = Number(document.getElementById("session-patient-id").value);
    const deviceId = document.getElementById("session-device-id").value.trim();
    if (!patientId || !deviceId) return showToast("Hãy chọn bệnh nhân và nhập Device ID.", "error");
    setBusy(event.currentTarget, true, "Đang bắt đầu...");
    try {
      await apiFetch("/api/admin/measurement-sessions/start", {
        method: "POST",
        data: { patient_id: patientId, device_id: deviceId },
      });
      await loadActiveSession();
      showToast("Phiên đo đã bắt đầu.");
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      setBusy(event.currentTarget, false);
      renderActiveSession();
    }
  });

  document.getElementById("end-session-button").addEventListener("click", async (event) => {
    if (!activeSession) return;
    setBusy(event.currentTarget, true, "Đang kết thúc...");
    try {
      await apiFetch(`/api/admin/measurement-sessions/${activeSession.id}/end`, { method: "POST", data: {} });
      activeSession = null;
      renderActiveSession();
      await loadAdminHistory();
      showToast("Phiên đo đã kết thúc.");
    } catch (error) {
      showToast(error.message, "error");
    } finally {
      setBusy(event.currentTarget, false);
      renderActiveSession();
    }
  });

  document.getElementById("history-patient-id").addEventListener("change", () => {
    adminLastMeasurementId = undefined;
    Promise.all([loadAdminHistory(), loadAdminMonitoring()])
      .catch((error) => showToast(error.message, "error"));
  });
}

const adminReportState = {
  users: [],
  measurements: [],
  pagination: { page: 1, pages: 0, total: 0, limit: 50 },
};

function renderAdminUsers() {
  const body = document.getElementById("admin-user-table-body");
  const select = document.getElementById("admin-filter-user");
  document.getElementById("admin-user-count").textContent = adminReportState.users.length;
  body.innerHTML = adminReportState.users.length
    ? adminReportState.users.map((user) => `
      <tr>
        <td><strong>${escapeHtml(user.username)}</strong></td>
        <td>${escapeHtml(user.patient_code)}</td>
        <td>${escapeHtml(user.full_name)}</td>
        <td><span class="account-state ${user.is_active ? "" : "missing"}">${t(user.is_active ? "admin.active" : "admin.inactive")}</span></td>
        <td>${Number(user.measurement_count || 0)}</td>
      </tr>`).join("")
    : `<tr><td colspan="5" class="empty-cell">${escapeHtml(t("history.empty"))}</td></tr>`;

  const selected = select.value;
  select.replaceChildren();
  const allUsers = document.createElement("option");
  allUsers.value = "";
  allUsers.textContent = t("admin.allUsers");
  select.append(allUsers);
  adminReportState.users.forEach((user) => {
    const option = document.createElement("option");
    option.value = String(user.id);
    option.textContent = user.username;
    select.append(option);
  });
  if ([...select.options].some((option) => option.value === selected)) select.value = selected;
}

function renderAdminMeasurements() {
  const body = document.getElementById("admin-history-body");
  const table = document.getElementById("admin-history-table");
  const empty = document.getElementById("admin-history-empty");
  const pagination = adminReportState.pagination;
  const pages = Math.max(1, Number(pagination.pages || 0));
  if (!adminReportState.measurements.length) {
    body.replaceChildren();
    table.hidden = true;
    empty.hidden = false;
  } else {
    body.innerHTML = adminReportState.measurements.map((measurement) => {
      const sessionText = measurement.session_id === null
        ? t("admin.noSession")
        : `#${Number(measurement.session_id)} · ${escapeHtml(measurement.session_status || "—")}`;
      return `<tr>
        <td><time datetime="${escapeHtml(measurement.received_at)}">${formatVietnamMeasurementDateTime(measurement.received_at)}</time></td>
        <td><strong>${escapeHtml(measurement.username)}</strong></td>
        <td>${formatValue(measurement.bpm)} BPM</td>
        <td>${formatValue(measurement.spo2)}%</td>
        <td>${sessionText}</td>
        <td><span class="data-badge ${measurement.demo ? "demo" : "real"}">${t(measurement.demo ? "history.demo" : "history.real")}</span></td>
      </tr>`;
    }).join("");
    table.hidden = false;
    empty.hidden = true;
  }
  document.getElementById("admin-page-status").textContent = t("admin.pageStatus", {
    page: pagination.page,
    pages,
    total: pagination.total,
  });
  document.getElementById("admin-page-previous").disabled = pagination.page <= 1;
  document.getElementById("admin-page-next").disabled = pagination.page >= pages;
}

function adminFilterTimestamp(value) {
  if (!value) return "";
  return `${value.length === 16 ? `${value}:00` : value}+07:00`;
}

async function loadAdminReports(pageNumber = 1) {
  const parameters = new URLSearchParams({ page: String(pageNumber), limit: "50" });
  const userId = document.getElementById("admin-filter-user").value;
  const from = adminFilterTimestamp(document.getElementById("admin-filter-from").value);
  const to = adminFilterTimestamp(document.getElementById("admin-filter-to").value);
  if (userId) parameters.set("user_id", userId);
  if (from) parameters.set("from", from);
  if (to) parameters.set("to", to);
  const result = await apiFetch(`/api/admin/measurements?${parameters}`);
  adminReportState.measurements = result.measurements;
  adminReportState.pagination = result.pagination;
  renderAdminMeasurements();
}

async function initAdmin() {
  ensureDashboardFooter();
  document.querySelectorAll(".logout-button").forEach((button) => button.addEventListener("click", logout));
  const filter = document.getElementById("admin-history-filter");
  filter.addEventListener("submit", (event) => {
    event.preventDefault();
    loadAdminReports(1).catch((error) => showToast(error.message, "error"));
  });
  document.getElementById("admin-filter-reset").addEventListener("click", () => {
    filter.reset();
    loadAdminReports(1).catch((error) => showToast(error.message, "error"));
  });
  document.getElementById("admin-page-previous").addEventListener("click", () => {
    loadAdminReports(adminReportState.pagination.page - 1).catch((error) => showToast(error.message, "error"));
  });
  document.getElementById("admin-page-next").addEventListener("click", () => {
    loadAdminReports(adminReportState.pagination.page + 1).catch((error) => showToast(error.message, "error"));
  });

  try {
    const [auth, users] = await Promise.all([
      apiFetch("/api/auth/session"),
      apiFetch("/api/admin/users"),
    ]);
    document.getElementById("admin-username").textContent = auth.user.username;
    adminReportState.users = users.users;
    renderAdminUsers();
    await loadAdminReports(1);
  } catch (error) {
    showToast(error.message, "error");
  }

  languageRefreshers.add(() => {
    ensureDashboardFooter();
    renderAdminUsers();
    renderAdminMeasurements();
  });
}

function renderUserLatest(latest) {
  if (!latest) {
    document.getElementById("latest-bpm").textContent = "—";
    document.getElementById("latest-spo2").textContent = "—";
    document.getElementById("latest-time").textContent = "—";
    return;
  }
  document.getElementById("latest-bpm").textContent = formatValue(latest.bpm);
  document.getElementById("latest-spo2").textContent = formatValue(latest.spo2);
  document.getElementById("latest-time").textContent = formatVietnamMeasurementDateTime(latest.received_at);
}

function renderDeviceOverview(snapshot, state) {
  const latest = snapshot?.latest;
  const activeSession = snapshot?.active_session;
  const deviceId = latest?.device_id || activeSession?.device_id;
  setLiveStatus(document.getElementById("dashboard-device-status"), state);
  document.getElementById("latest-device-id").textContent = deviceId || t("device.notRecorded");
  document.getElementById("dashboard-connection-state").textContent = latest
    ? t(state.className === "stale" ? "device.staleData" : "device.dataReceived")
    : activeSession ? t("device.waiting") : t("device.noEvidence");
}

function renderUserConnectionError() {
  const state = { label: t("states.updateError"), className: "stale" };
  setLiveStatus(document.getElementById("user-live-status"), state);
  setLiveStatus(document.getElementById("dashboard-device-status"), state);
  document.getElementById("dashboard-connection-state").textContent = t("device.serverUnavailable");
}

function renderUserMeasurements(items) {
  const safeItems = Array.isArray(items)
    ? items.filter((item) => item && typeof item === "object")
    : [];
  userLastMeasurements = safeItems;
  const empty = document.getElementById("user-history-empty");
  const table = document.getElementById("user-history-table");
  renderUserLatest(safeItems[0] || null);
  if (!safeItems.length) {
    empty.textContent = t("history.empty");
    empty.hidden = false;
    table.hidden = true;
    return safeItems;
  }
  document.getElementById("user-history-body").innerHTML = measurementRows(safeItems, { includeDevice: false });
  empty.hidden = true;
  table.hidden = false;
  return safeItems;
}

function aiTrendMessage(result) {
  if (result?.label === "INSUFFICIENT_DATA" && result?.reason === "stale_data") {
    return t("ai.recommendation.STALE_DATA");
  }
  const state = ["INCREASING", "DECREASING", "STABLE", "FLUCTUATING", "INSUFFICIENT_DATA"].includes(result?.label)
    ? result.label
    : "UNKNOWN";
  return t(`ai.recommendation.${state}`);
}

function renderAiMetric(metric, result) {
  const card = document.getElementById(`ai-${metric}-card`);
  const label = document.getElementById(`ai-${metric}-label`);
  const dataStatus = document.getElementById(`ai-${metric}-data-status`)
    || document.getElementById(`ai-${metric}-samples`);
  const message = document.getElementById(`ai-${metric}-message`);
  if (!card || !label || !message) return;
  const classifiedStates = ["INCREASING", "DECREASING", "STABLE", "FLUCTUATING"];
  const state = [...classifiedStates, "INSUFFICIENT_DATA"].includes(result?.label)
    ? result.label
    : "UNKNOWN";
  const hasEnoughData = classifiedStates.includes(state) && result?.reason !== "stale_data";
  const visualState = state === "INSUFFICIENT_DATA" && result?.reason === "stale_data"
    ? "stale-data"
    : state.toLowerCase().replaceAll("_", "-");
  card.className = `ai-trend-card state-${visualState}`;
  label.textContent = t(`ai.label.${state}`);
  if (dataStatus) {
    dataStatus.className = `ai-data-status ${hasEnoughData ? "is-enough" : "is-insufficient"}`;
    dataStatus.textContent = t(hasEnoughData ? "ai.dataEnough" : "ai.dataInsufficient");
  }
  message.textContent = aiTrendMessage(result || { label: "INSUFFICIENT_DATA" });
}

function timezoneAwareTimestampMillis(value) {
  if (typeof value !== "string" || !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value)) return NaN;
  return Date.parse(value);
}

function scheduleAiStalenessRefresh(payload) {
  if (payload?.range) {
    userAiRefreshAt = null;
    return;
  }
  const windowEndTimes = [payload?.bpm?.window_ended_at, payload?.spo2?.window_ended_at]
    .map(timezoneAwareTimestampMillis)
    .filter(Number.isFinite);
  userAiRefreshAt = windowEndTimes.length
    ? Math.min(...windowEndTimes) + AI_STALE_AFTER_MS
    : null;
}

function renderAiTrends(payload) {
  userLastAiPayload = payload;
  const analyzedRange = payload?.range || selectedChartRange;
  const aiPeriod = document.getElementById("ai-analysis-period");
  if (aiPeriod) aiPeriod.textContent = t(`ai.period.${analyzedRange}`);
  renderAiMetric("bpm", payload.bpm);
  renderAiMetric("spo2", payload.spo2);
  scheduleAiStalenessRefresh(payload);
  const metrics = [payload?.bpm, payload?.spo2];
  const classifiedLabels = new Set(["INCREASING", "DECREASING", "STABLE", "FLUCTUATING"]);
  const classifiedCount = metrics.filter((result) => classifiedLabels.has(result?.label)).length;
  const staleCount = metrics.filter((result) => result?.label === "INSUFFICIENT_DATA" && result?.reason === "stale_data").length;
  const insufficientCount = metrics.filter((result) => result?.label === "INSUFFICIENT_DATA").length;
  let statusKey = "ai.resultUnavailable";
  let statusClass = "no-data";
  if (classifiedCount === metrics.length) {
    statusKey = "ai.analyzed";
    statusClass = payload?.range ? "analyzed" : "new-data";
  } else if (staleCount === metrics.length) {
    statusKey = "ai.dataStale";
    statusClass = "stale";
  } else if (classifiedCount > 0) {
    statusKey = "ai.partial";
  } else if (insufficientCount === metrics.length) {
    statusKey = "ai.insufficient";
  } else if (insufficientCount > 0) {
    statusKey = "ai.partial";
  }
  document.getElementById("ai-analysis-status").className = `live-status ${statusClass}`;
  document.getElementById("ai-analysis-status").textContent = t(statusKey);
  const newestMeasurements = metrics
    .map((result) => result?.newest_measurement_at)
    .filter((value) => Number.isFinite(timezoneAwareTimestampMillis(value)))
    .sort((left, right) => timezoneAwareTimestampMillis(right) - timezoneAwareTimestampMillis(left));
  document.getElementById("ai-analysis-time").textContent = payload?.range && newestMeasurements.length
    ? t("ai.latestData", { time: formatVietnamMeasurementDateTime(newestMeasurements[0]) })
    : payload.analyzed_at
      ? formatVietnamTime(payload.analyzed_at, true)
      : t("ai.noTime");
}

function renderAiError() {
  userLastAiPayload = null;
  userAiRefreshAt = null;
  const fallback = { label: "UNKNOWN", sample_count: 0, reason: "api_error" };
  renderAiMetric("bpm", fallback);
  renderAiMetric("spo2", fallback);
  document.getElementById("ai-analysis-status").className = "live-status stale";
  document.getElementById("ai-analysis-status").textContent = t("ai.unavailable");
  document.getElementById("ai-analysis-time").textContent = t("ai.retry");
}

async function loadUserAiTrends(signal, range = selectedChartRange) {
  const requestedRange = range;
  const requestId = ++aiRangeRequestId;
  try {
    const result = await apiFetch(
      `/api/user/ai-trends?range=${encodeURIComponent(requestedRange)}`,
      { signal },
    );
    if (requestId !== aiRangeRequestId || requestedRange !== selectedChartRange) {
      return null;
    }
    renderAiTrends(result);
    return result;
  } catch (error) {
    if (error.name === "AbortError") throw error;
    if (requestId !== aiRangeRequestId || requestedRange !== selectedChartRange) {
      return null;
    }
    renderAiError();
    return null;
  }
}

async function loadUserMeasurements(signal) {
  const [items] = await Promise.all([
    apiFetch("/api/measurements?limit=100", { signal }),
    loadUserChartMeasurements(signal),
  ]);
  const renderedItems = renderUserMeasurements(items);
  userLastMeasurementId = renderedItems[0]?.id ?? null;
  return renderedItems;
}

async function loadUserMonitoring(signal) {
  try {
    const snapshot = await apiFetch("/api/user/monitoring", { signal });
    userLastMonitoringSnapshot = snapshot;
    const latest = snapshot.latest;
    const historyUninitialized = userLastMeasurementId === undefined;
    const isNew = latest !== null && !historyUninitialized && latest.id !== userLastMeasurementId;
    const measurementChanged = historyUninitialized || isNew || (latest === null && userLastMeasurementId !== null);
    const aiRefreshDue = Number.isFinite(userAiRefreshAt) && Date.now() >= userAiRefreshAt;
    const state = monitoringState(snapshot, isNew);
    renderUserLatest(latest);
    setLiveStatus(document.getElementById("user-live-status"), state);
    renderDeviceOverview(snapshot, state);
    if (measurementChanged) {
      await Promise.all([
        loadUserMeasurements(signal),
        loadUserAiTrends(signal),
      ]);
    } else if (latest) {
      userLastMeasurementId = latest.id;
    }
    if (!measurementChanged && aiRefreshDue) await loadUserAiTrends(signal);
  } catch (error) {
    if (error.name === "AbortError") throw error;
    renderUserConnectionError();
    throw error;
  }
}

function ensureDashboardFooter() {
  const main = document.querySelector(".dashboard-main, .admin-readonly-shell");
  if (!main) return;
  const legacyTimezoneNote = main.querySelector(".timezone-note");
  let footer = main.querySelector(".dashboard-footer");
  if (!footer) {
    footer = document.createElement("footer");
    footer.className = "dashboard-footer";
    if (legacyTimezoneNote) legacyTimezoneNote.replaceWith(footer);
    else main.append(footer);
  } else {
    legacyTimezoneNote?.remove();
    if (footer !== main.lastElementChild) main.append(footer);
  }

  if (!footer.querySelector(".dashboard-footer-columns")) {
    const translatedParagraph = (key) => {
      const paragraph = document.createElement("p");
      paragraph.dataset.i18n = key;
      paragraph.textContent = t(key);
      return paragraph;
    };
    const columns = document.createElement("div");
    columns.className = "dashboard-footer-columns";
    const project = document.createElement("section");
    project.className = "dashboard-footer-column";
    const brand = document.createElement("strong");
    brand.className = "footer-brand";
    brand.textContent = "Vital Signs Monitor";
    project.append(
      brand,
      translatedParagraph("footer.projectInfo"),
      translatedParagraph("footer.university"),
      translatedParagraph("footer.faculty"),
      translatedParagraph("footer.program"),
    );

    const student = document.createElement("section");
    student.className = "dashboard-footer-column";
    const studentHeading = document.createElement("strong");
    studentHeading.dataset.i18n = "footer.studentInfo";
    studentHeading.textContent = t("footer.studentInfo");
    const contact = translatedParagraph("footer.contact");
    contact.className = "footer-contact-label";
    const emails = document.createElement("div");
    emails.className = "footer-email-list";
    const emailDefinitions = [
      ["trankienduc401205@gmail.com", "footer.gmailAria"],
      ["423H0027@student.tdtu.edu.vn", "footer.studentEmailAria"],
    ];
    emailDefinitions.forEach(([address, ariaKey]) => {
      const link = document.createElement("a");
      link.href = `mailto:${address}`;
      link.dataset.i18nAriaLabel = ariaKey;
      link.setAttribute("aria-label", t(ariaKey));
      link.textContent = address;
      emails.append(link);
    });
    student.append(
      studentHeading,
      translatedParagraph("footer.studentName"),
      translatedParagraph("footer.studentId"),
      contact,
      emails,
    );
    columns.append(project, student);

    const copyright = translatedParagraph("footer.copyright");
    copyright.className = "dashboard-footer-copyright";
    footer.replaceChildren(columns, copyright);
  }

  footer.querySelectorAll("[data-i18n]").forEach((element) => {
    element.textContent = t(element.dataset.i18n);
  });
  footer.querySelectorAll("[data-i18n-aria-label]").forEach((element) => {
    element.setAttribute("aria-label", t(element.dataset.i18nAriaLabel));
  });
}

function renderDashboardGreeting() {
  const intro = document.querySelector(".dashboard-intro");
  const greeting = document.getElementById("dashboard-greeting") || intro?.querySelector("h1");
  if (!greeting) return;
  const eyebrow = intro?.querySelector(".eyebrow");
  if (eyebrow?.dataset.i18n === "dashboard.greeting") eyebrow.dataset.i18n = "nav.overview";
  if (eyebrow) eyebrow.textContent = t(eyebrow.dataset.i18n || "nav.overview");
  greeting.id = "dashboard-greeting";
  greeting.removeAttribute("data-i18n");
  const username = typeof userAccount?.username === "string" ? userAccount.username.trim() : "";
  greeting.textContent = username
    ? t("dashboard.personalGreeting", { username })
    : t("dashboard.greetingLoading");
}

function normalizeUserDashboardPresentation() {
  document.querySelectorAll(
    "#bpm-chart-status, #spo2-chart-status, .chart-card-heading > small",
  ).forEach((element) => element.remove());

  const aiPanel = document.getElementById("ai");
  const aiHeading = aiPanel?.querySelector(".ai-heading");
  if (!aiPanel || !aiHeading) return;
  aiHeading.querySelectorAll(".eyebrow, [data-i18n='ai.model']")
    .forEach((element) => element.remove());

  const disclaimers = [...aiPanel.querySelectorAll(".ai-disclaimer")];
  const disclaimer = disclaimers.shift() || document.createElement("p");
  disclaimers.forEach((duplicate) => duplicate.remove());
  disclaimer.className = "ai-disclaimer";
  disclaimer.dataset.i18n = "ai.disclaimer";
  disclaimer.textContent = t("ai.disclaimer");
  aiHeading.insertAdjacentElement("afterend", disclaimer);
}

async function initUser() {
  normalizeUserDashboardPresentation();
  ensureDashboardFooter();
  initDashboardNavigation();
  initChartRangeFilter();
  document.querySelectorAll(".logout-button").forEach((button) => button.addEventListener("click", logout));
  try {
    const [auth, profile, measurements, chartMeasurements] = await Promise.all([
      apiFetch("/api/auth/session"),
      apiFetch("/api/user/profile"),
      apiFetch("/api/measurements?limit=100"),
      apiFetch(`/api/measurements?range=${encodeURIComponent(selectedChartRange)}`),
    ]);
    userProfile = profile;
    userAccount = auth.user;
    const profileName = document.getElementById("user-name");
    profileName.removeAttribute("data-i18n");
    profileName.textContent = profile.full_name;
    document.getElementById("user-code").textContent = t("dashboard.patientCode", { value: profile.patient_code });
    document.getElementById("account-username").textContent = auth.user.username;
    document.getElementById("account-avatar").textContent = auth.user.username.charAt(0).toUpperCase();
    renderDashboardGreeting();
    const renderedMeasurements = renderUserMeasurements(measurements);
    userChartMeasurements = Array.isArray(chartMeasurements) ? chartMeasurements : [];
    renderMeasurementCharts(userChartMeasurements);
    userLastMeasurementId = renderedMeasurements[0]?.id ?? null;
    await loadUserAiTrends();
  } catch (error) {
    renderUserConnectionError();
    renderMeasurementLoadError();
    const historyEmpty = document.getElementById("user-history-empty");
    historyEmpty.textContent = t("history.loadError");
    historyEmpty.hidden = false;
    document.getElementById("user-history-table").hidden = true;
    showToast(error.message, "error");
  }
  languageRefreshers.add(() => {
    normalizeUserDashboardPresentation();
    ensureDashboardFooter();
    renderDashboardGreeting();
    if (userProfile) {
      const profileName = document.getElementById("user-name");
      profileName.removeAttribute("data-i18n");
      profileName.textContent = userProfile.full_name;
      document.getElementById("user-code").textContent = t("dashboard.patientCode", { value: userProfile.patient_code });
    }
    renderUserMeasurements(userLastMeasurements);
    renderMeasurementCharts(userChartMeasurements);
    if (userLastMonitoringSnapshot) {
      const state = monitoringState(userLastMonitoringSnapshot, false);
      setLiveStatus(document.getElementById("user-live-status"), state);
      renderDeviceOverview(userLastMonitoringSnapshot, state);
    }
    if (userLastAiPayload) renderAiTrends(userLastAiPayload);
    else updateChartRangeButtons();
  });
  beginPolling(loadUserMonitoring);
}

initLanguageSwitcher();
if (page === "login") initLogin();
if (page === "register") initRegistration();
if (page === "admin") initAdmin();
if (page === "user") initUser();

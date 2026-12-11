from rest_framework.throttling import AnonRateThrottle


class LoginRateThrottle(AnonRateThrottle):
    scope = "login"


class PasswordResetRateThrottle(AnonRateThrottle):
    scope = "password_reset"


class RegisterRateThrottle(AnonRateThrottle):
    scope = "register"


class ResendVerificationRateThrottle(AnonRateThrottle):
    scope = "resend_verification"


class OtpVerifyRateThrottle(AnonRateThrottle):
    scope = "otp_verify"


class TokenValidateRateThrottle(AnonRateThrottle):
    scope = "token_validate"


class VendorHistoryRateThrottle(AnonRateThrottle):
    scope = "vendor_history"
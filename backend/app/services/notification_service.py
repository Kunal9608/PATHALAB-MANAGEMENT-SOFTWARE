"""
Notification service — abstracted provider interface.
Only EmailProvider is implemented. WhatsApp/SMS are stubs.
"""
import logging
import urllib.request
import urllib.error
import json
import base64
import httpx
from typing import Optional, Dict, Any
from abc import ABC, abstractmethod
from backend.app.config import settings

logger = logging.getLogger(__name__)

EMAIL_NOTIFICATIONS_ENABLED = True


class NotificationProvider(ABC):
    @abstractmethod
    def send(self, event_type: str, recipient_email: str, context: Dict[str, Any]) -> bool:
        pass


class EmailProvider(NotificationProvider):
    BRAND = "Akriti Diagnostics Center"
    BRAND_SHORT = "Akriti Diagnostics"
    # Obsidian / Electric Cobalt / Volt Lime dark theme matching the redesigned app UI.
    COLORS = {
        "page": "#030407",
        "surface": "#0B0E17",
        "surface_elevated": "#111624",
        "surface_input": "#06080E",
        "footer": "#07090F",
        "border": "#1C2438",
        "border_cobalt": "#1E3A6E",
        "ink": "#F5F7FA",
        "body": "#CBD5E1",
        "muted": "#9BA7C0",
        "faint": "#677593",
        "cobalt": "#1558C9",
        "cobalt_soft": "#0E1D3B",
        "blue_light": "#93C5FD",
        "volt": "#D4FF24",
        "volt_bg": "#1A220A",
        "volt_border": "#4D6110",
        "success": "#6EE7B7",
        "success_bg": "#0A251D",
        "success_border": "#10B981",
        "warning": "#FCD34D",
        "warning_bg": "#241B09",
        "warning_border": "#D97706",
        "danger": "#FCA5A5",
        "danger_bg": "#261015",
        "danger_border": "#EF4444",
    }

    @staticmethod
    def _value(context: Dict[str, Any], key: str, default: str = "") -> str:
        value = context.get(key, default)
        return default if value is None else str(value)

    @staticmethod
    def _escape(value: Any) -> str:
        # Escape dynamic values before inserting them into HTML email content.
        import html
        return html.escape("" if value is None else str(value), quote=True)

    @staticmethod
    def _subject_value(value: Any) -> str:
        # Prevent line breaks in dynamic subject fragments.
        return " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())[:120]

    @staticmethod
    def _lab_brand() -> tuple[str, str]:
        try:
            from backend.app.core.lab_settings import get_effective_lab_settings
            name = get_effective_lab_settings().get("lab_name") or settings.LAB_NAME or "Akriti Diagnostics Center"
        except Exception:
            name = getattr(settings, "LAB_NAME", None) or "Akriti Diagnostics Center"
        mark = next((ch.upper() for ch in str(name) if ch.isalnum()), "A")
        return str(name), mark

    def _layout(
        self,
        *,
        preheader: str,
        title: str,
        content: str,
        badge: str = "LAB NOTIFICATION",
        badge_tone: str = "cobalt",
        subtitle: str = "",
        footer_note: Optional[str] = None,
    ) -> str:
        # Email-client-safe dark-theme layout.
        lab_name, brand_mark = self._lab_brand()
        if footer_note is None:
            footer_note = f"This is an automated message from {lab_name}."
        safe_preheader = self._escape(preheader)
        safe_title = self._escape(title)
        safe_badge = self._escape(badge)
        safe_subtitle = self._escape(subtitle)
        safe_footer = self._escape(footer_note)
        safe_lab_name = self._escape(lab_name)
        safe_mark = self._escape(brand_mark)
        c = self.COLORS

        tone_map = {
            "cobalt": (c["cobalt_soft"], c["border_cobalt"], c["blue_light"]),
            "volt": (c["volt_bg"], c["volt_border"], c["volt"]),
            "success": (c["success_bg"], c["success_border"], c["success"]),
            "warning": (c["warning_bg"], c["warning_border"], c["warning"]),
            "danger": (c["danger_bg"], c["danger_border"], c["danger"]),
        }
        badge_bg, badge_border, badge_fg = tone_map.get(badge_tone, tone_map["cobalt"])
        subtitle_html = (
            f'<div style="margin-top:6px;font-family:\'Segoe UI\',Arial,Helvetica,sans-serif;font-size:13px;line-height:20px;color:{c["body"]};opacity:0.9;">{safe_subtitle}</div>'
            if safe_subtitle
            else ""
        )

        return f'''<!doctype html>
<html lang="en" style="color-scheme:dark;supported-color-schemes:dark;">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="dark">
  <meta name="supported-color-schemes" content="dark">
  <title>{safe_title}</title>
</head>
<body bgcolor="{c['page']}" style="margin:0;padding:0;background-color:{c['page']};font-family:'Segoe UI',Arial,Helvetica,sans-serif;color:{c['body']};-webkit-text-size-adjust:100%;color-scheme:dark;">
  <div style="display:none!important;visibility:hidden;opacity:0;color:transparent;height:0;width:0;overflow:hidden;mso-hide:all;max-height:0;">{safe_preheader}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['page']}" style="width:100%;border-collapse:collapse;background-color:{c['page']};">
    <tr><td align="center" style="padding:28px 12px 32px;">
      <table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface']}" style="width:100%;max-width:600px;border-collapse:separate;border-spacing:0;background-color:{c['surface']};border:1px solid {c['border']};border-radius:14px;overflow:hidden;">
        <!-- Top Cobalt & Volt Accent Strip -->
        <tr>
          <td height="4" bgcolor="{c['cobalt']}" style="height:4px;line-height:4px;font-size:0;background:linear-gradient(90deg,{c['cobalt']} 0%,{c['volt']} 100%);">&nbsp;</td>
        </tr>
        <!-- Brand Header Bar -->
        <tr>
          <td bgcolor="{c['footer']}" style="padding:18px 26px;background-color:{c['footer']};border-bottom:1px solid {c['border']};">
            <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;">
              <tr>
                <td width="44" valign="middle" style="width:44px;padding:0 12px 0 0;">
                  <table role="presentation" width="38" height="38" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['cobalt']}" style="width:38px;height:38px;border-collapse:separate;border-spacing:0;background-color:{c['cobalt']};background-image:linear-gradient(135deg,#1558C9 0%,#0E3C8C 100%);border:1px solid {c['volt_border']};border-radius:10px;">
                    <tr><td align="center" valign="middle" style="font-family:Arial,Helvetica,sans-serif;font-size:17px;line-height:36px;font-weight:800;color:#FFFFFF;">{safe_mark}</td></tr>
                  </table>
                </td>
                <td valign="middle">
                  <div style="font-family:'Segoe UI',Arial,Helvetica,sans-serif;font-size:15px;line-height:20px;font-weight:700;letter-spacing:-0.2px;color:{c['ink']};">{safe_lab_name}</div>
                  <div style="font-family:'Segoe UI',Arial,Helvetica,sans-serif;font-size:10px;line-height:14px;font-weight:700;letter-spacing:0.9px;text-transform:uppercase;color:{c['faint']};">LAB MANAGEMENT</div>
                </td>
                <td align="right" valign="middle">
                  <span style="display:inline-block;padding:4px 10px;border-radius:999px;background-color:{badge_bg};border:1px solid {badge_border};font-family:Arial,Helvetica,sans-serif;font-size:10px;line-height:14px;font-weight:700;letter-spacing:0.7px;text-transform:uppercase;color:{badge_fg};white-space:nowrap;">{safe_badge}</span>
                </td>
              </tr>
            </table>
          </td>
        </tr>
        <!-- Hero Banner -->
        <tr>
          <td bgcolor="#0F254E" style="padding:22px 28px;background-color:#0F254E;background-image:linear-gradient(135deg,#0B0E17 0%,#1558C9 100%);border-bottom:2px solid {c['volt']};">
            <h1 style="margin:0;font-family:'Segoe UI',Arial,Helvetica,sans-serif;font-size:23px;line-height:30px;font-weight:700;letter-spacing:-0.4px;color:#FFFFFF;">{safe_title}</h1>
            {subtitle_html}
          </td>
        </tr>
        <!-- Main Content -->
        <tr>
          <td bgcolor="{c['surface']}" style="padding:28px 28px 26px;background-color:{c['surface']};font-family:'Segoe UI',Arial,Helvetica,sans-serif;">
            <div style="font-size:15px;line-height:24px;color:{c['body']};">{content}</div>
          </td>
        </tr>
        <!-- Footer -->
        <tr>
          <td bgcolor="{c['footer']}" style="padding:18px 28px 20px;background-color:{c['footer']};border-top:1px solid {c['border']};font-family:'Segoe UI',Arial,Helvetica,sans-serif;">
            <div style="font-size:12px;line-height:19px;color:{c['muted']};">{safe_footer}</div>
            <div style="padding-top:7px;font-size:11px;line-height:17px;font-weight:700;letter-spacing:0.6px;color:{c['ink']};text-transform:uppercase;">DO NOT REPLY TO THIS EMAIL.</div>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>'''

    def _code_panel(self, code: str, label: str = "Your one-time code", tone: str = "volt") -> str:
        # Dark recessed verification code card with Volt Lime / semantic accent.
        c = self.COLORS
        safe_label = self._escape(label)
        safe_code = self._escape(code)
        accent_color = c["danger"] if tone == "danger" else (c["warning"] if tone == "warning" else c["volt"])
        border_color = c["danger_border"] if tone == "danger" else (c["warning_border"] if tone == "warning" else c["border_cobalt"])
        return f'''<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:separate;border-spacing:0;margin:22px 0 20px;">
  <tr>
    <td align="center" bgcolor="{c['surface_input']}" style="padding:22px 16px;background-color:{c['surface_input']};border:1px solid {border_color};border-top:3px solid {accent_color};border-radius:12px;text-align:center;">
      <div style="text-align:center;font-family:Arial,Helvetica,sans-serif;font-size:11px;line-height:16px;font-weight:700;letter-spacing:0.9px;text-transform:uppercase;color:{c['muted']};">{safe_label}</div>
      <div style="padding-top:10px;text-align:center;font-family:'Courier New',Courier,monospace;font-size:32px;line-height:40px;font-weight:700;letter-spacing:6px;color:{accent_color};overflow-wrap:anywhere;">{safe_code}</div>
      <div style="padding-top:10px;text-align:center;">
        <span style="display:inline-block;padding:3px 10px;border-radius:999px;background-color:{c['surface_elevated']};border:1px solid {c['border']};font-family:Arial,Helvetica,sans-serif;font-size:11px;line-height:16px;font-weight:600;color:{c['muted']};">Valid for 5 minutes</span>
      </div>
    </td>
  </tr>
</table>'''

    def _callout(self, text: str, tone: str = "cobalt") -> str:
        c = self.COLORS
        tone_map = {
            "cobalt": (c["cobalt_soft"], c["cobalt"], c["body"]),
            "warning": (c["warning_bg"], c["warning_border"], c["warning"]),
            "danger": (c["danger_bg"], c["danger_border"], c["danger"]),
            "success": (c["success_bg"], c["success_border"], c["success"]),
        }
        bg, border_left, fg = tone_map.get(tone, tone_map["cobalt"])
        return f'''<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:separate;border-spacing:0;margin:16px 0 0;">
  <tr>
    <td bgcolor="{bg}" style="padding:12px 15px;background-color:{bg};border:1px solid {c['border']};border-left:3px solid {border_left};border-radius:8px;font-size:13px;line-height:20px;color:{fg};">
      {text}
    </td>
  </tr>
</table>'''

    def _render_template(self, event_type: str, context: Dict[str, Any]):
        # Return subject, HTML and plain-text bodies for each notification event.
        c = self.COLORS
        raw_name = self._value(context, "name", "there").strip() or "there"
        name = self._escape(raw_name)
        raw_patient_name = self._value(context, "patient_name", "Patient").strip() or "Patient"
        patient_name = self._escape(raw_patient_name)
        raw_patient_code = self._value(context, "patient_code").strip()
        patient_code = self._escape(raw_patient_code)
        raw_otp = self._value(context, "otp").strip()
        otp = self._escape(raw_otp)
        raw_temp_password = self._value(context, "temp_password").strip()
        temp_password = self._escape(raw_temp_password)
        raw_staff_code = self._value(context, "staff_code").strip()
        staff_code = self._escape(raw_staff_code)
        can_create_admins = bool(context.get("can_create_admins", False))
        lab_name, _ = self._lab_brand()
        lab_name_html = self._escape(lab_name)

        if event_type == "otp":
            subject = f"Your verification code | {lab_name}"
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Hello {name},</p>
<p style="margin:0;color:{c['body']};">Use this one-time code to complete verification in {lab_name_html}.</p>
{self._code_panel(raw_otp)}
<p style="margin:0 0 8px;font-size:13px;line-height:21px;color:{c['muted']};">For your security, do not share this code with anyone.</p>
<p style="margin:0;font-size:13px;line-height:21px;color:{c['faint']};">Didn't request a code? You can safely ignore this email.</p>'''
            text_body = f"Hello {raw_name},\n\nYour verification code is: {raw_otp}\n\nUse it in {lab_name} to complete verification. It is valid for 5 minutes. Do not share it with anyone. If you did not request it, ignore this email."
            html_body = self._layout(
                preheader="Your verification code is inside. It is valid for 5 minutes.",
                title="Your verification code",
                subtitle="One-time security verification",
                badge="VERIFICATION",
                badge_tone="volt",
                content=content,
            )

        elif event_type == "password_reset":
            subject = f"Password reset code | {lab_name}"
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Hello {name},</p>
<p style="margin:0;color:{c['body']};">We received a request to reset your password. Enter the code below on the password-reset screen to continue.</p>
{self._code_panel(raw_otp, "Password reset code", tone="warning")}
<p style="margin:0;font-size:13px;line-height:21px;color:{c['muted']};">This code expires in 5 minutes. Keep it private and do not forward this email.</p>
{self._callout("If you didn't request a password reset, don't use this code and contact your administrator through a trusted channel immediately.", tone="warning")}'''
            text_body = f"Hello {raw_name},\n\nYour password reset code is: {raw_otp}\n\nEnter it on the password-reset screen. It expires in 5 minutes. Do not share it. If you did not request a reset, do not use the code and contact your administrator through a trusted channel if concerned."
            html_body = self._layout(
                preheader="Use this code on the password-reset screen. It expires in 5 minutes.",
                title="Reset your password",
                subtitle="Account credential recovery request",
                badge="SECURITY",
                badge_tone="warning",
                content=content,
            )

        elif event_type == "password_change":
            subject = f"Confirm your password change | {lab_name}"
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Hello {name},</p>
<p style="margin:0;color:{c['body']};">Enter this verification code in the app to confirm your password-change request.</p>
{self._code_panel(raw_otp, "Password change code", tone="volt")}
<p style="margin:0;font-size:13px;line-height:21px;color:{c['muted']};">The code expires in 5 minutes. Do not share it with anyone.</p>
{self._callout("If you did not request this change, do not use the code and contact your administrator through a trusted channel.", tone="warning")}'''
            text_body = f"Hello {raw_name},\n\nYour password-change code is: {raw_otp}\n\nEnter it in the app to confirm your request. It expires in 5 minutes. Do not share it. If you did not request this change, do not use the code and contact your administrator through a trusted channel."
            html_body = self._layout(
                preheader="Confirm your password-change request with this code.",
                title="Confirm password change",
                subtitle="Security verification for credential update",
                badge="PASSWORD UPDATE",
                badge_tone="volt",
                content=content,
            )

        elif event_type == "delete_verify":
            subject = f"Confirm your deletion request | {lab_name}"
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Hello {name},</p>
<p style="margin:0;color:{c['body']};">A verification code was requested for a patient-data deletion action. Only continue if you started this request in the application.</p>
{self._code_panel(raw_otp, "Deletion confirmation code", tone="danger")}
<p style="margin:0;font-size:13px;line-height:21px;color:{c['muted']};">This code expires in 5 minutes. Entering it verifies the request; it does not, by itself, mean deletion has completed.</p>
{self._callout("If you did not start this request, do not use or share this code. Contact your administrator through a trusted channel immediately.", tone="danger")}'''
            text_body = f"Hello {raw_name},\n\nA code was requested to verify a patient-data deletion action: {raw_otp}\n\nOnly use it if you started the request in the application. It expires in 5 minutes. The code does not itself confirm that deletion is complete. If you did not start this request, do not use or share the code and contact your administrator."
            html_body = self._layout(
                preheader="A verification code was requested for a sensitive action.",
                title="Confirm deletion request",
                subtitle="High-sensitivity action authorization",
                badge="SENSITIVE ACTION",
                badge_tone="danger",
                content=content,
                footer_note="This email contains a sensitive verification code. Keep it private.",
            )

        elif event_type == "admin_create":
            subject = f"Authorize new admin account | {lab_name}"
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Hello {name},</p>
<p style="margin:0;color:{c['body']};">A one-time security code was requested to authorize registering a new Administrator account in {lab_name_html}.</p>
{self._code_panel(raw_otp, "Admin authorization code", tone="warning")}
<p style="margin:0;font-size:13px;line-height:21px;color:{c['muted']};">Enter this code inside Manage Staff to authorize creating the new admin account. It expires in 5 minutes.</p>
{self._callout("If you did not initiate a new administrator registration, do not share this code and review your active admin sessions immediately.", tone="danger")}'''
            text_body = f"Hello {raw_name},\n\nUse this one-time security code to authorize creating a new Administrator account in {lab_name}: {raw_otp}\n\nIt expires in 5 minutes. If you did not initiate this request, do not share this code."
            html_body = self._layout(
                preheader="Security OTP to authorize creating a new Administrator account.",
                title="Authorize admin creation",
                subtitle="Administrator privilege verification",
                badge="PRIVILEGED ACTION",
                badge_tone="danger",
                content=content,
                footer_note="This verification code authorizes creating an administrator account. Keep it strictly confidential.",
            )

        elif event_type == "welcome_admin":
            subject = f"Your administrator account is ready | {lab_name}"
            admin_id_block = f'''<div style="font-size:11px;line-height:16px;font-weight:700;letter-spacing:0.8px;text-transform:uppercase;color:{c['muted']};">Administrator ID</div>
<div style="padding-top:6px;padding-bottom:14px;font-family:'Courier New',Courier,monospace;font-size:16px;line-height:22px;font-weight:700;color:{c['ink']};overflow-wrap:anywhere;">{staff_code or 'Assigned'}</div>'''
            perm_text = "Authorized to create additional administrators" if can_create_admins else "Standard administrator (cannot create new administrators)"
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Welcome, {name}.</p>
<p style="margin:0 0 18px;color:{c['body']};">Your {lab_name_html} Administrator account has been provisioned. Use the credentials below to sign in and set your own password on first login.</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;">
  <tr>
    <td bgcolor="{c['surface_input']}" style="padding:18px 20px;background-color:{c['surface_input']};border:1px solid {c['border_cobalt']};border-left:3px solid {c['volt']};border-radius:10px;">
      {admin_id_block}
      <div style="font-size:11px;line-height:16px;font-weight:700;letter-spacing:0.8px;text-transform:uppercase;color:{c['muted']};">Temporary Password</div>
      <div style="padding-top:6px;padding-bottom:14px;font-family:'Courier New',Courier,monospace;font-size:18px;line-height:26px;font-weight:700;color:{c['volt']};overflow-wrap:anywhere;word-break:break-word;">{temp_password}</div>
      <div style="font-size:11px;line-height:16px;font-weight:700;letter-spacing:0.8px;text-transform:uppercase;color:{c['muted']};">Role &amp; Permission Level</div>
      <div style="padding-top:6px;font-size:13px;line-height:20px;font-weight:600;color:{c['ink']};">{self._escape(perm_text)}</div>
    </td>
  </tr>
</table>
<p style="margin:0 0 8px;font-size:13px;line-height:21px;color:{c['muted']};">You will be required to change this temporary password immediately on first login. Never share these credentials.</p>
<p style="margin:0;font-size:13px;line-height:21px;color:{c['faint']};">If you were not expecting this administrator account, report it immediately before signing in.</p>'''
            text_body = f"Welcome, {raw_name}.\n\nYour {lab_name} administrator account has been created.\nAdministrator ID: {raw_staff_code or 'Assigned'}\nTemporary Password: {raw_temp_password}\nPermission Level: {perm_text}\n\nChange this password on your first login. Never share it."
            html_body = self._layout(
                preheader=f"Your {lab_name} Administrator account is ready.",
                title="Administrator account ready",
                subtitle=f"{lab_name} Management",
                badge="ADMIN ACCOUNT",
                badge_tone="cobalt",
                content=content,
                footer_note="This email contains privileged sign-in credentials. Store them securely.",
            )

        elif event_type == "welcome_staff":
            subject = f"Your staff account is ready | {lab_name}"
            staff_id_row = f'''<div style="font-size:11px;line-height:16px;font-weight:700;letter-spacing:0.8px;text-transform:uppercase;color:{c['muted']};">Staff ID</div>
<div style="padding-top:6px;padding-bottom:14px;font-family:'Courier New',Courier,monospace;font-size:16px;line-height:22px;font-weight:700;color:{c['ink']};overflow-wrap:anywhere;">{staff_code}</div>''' if raw_staff_code else ""
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Welcome, {name}.</p>
<p style="margin:0 0 18px;color:{c['body']};">Your {lab_name_html} staff account has been provisioned. Use the temporary credential below to sign in to the system.</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;">
  <tr>
    <td bgcolor="{c['surface_input']}" style="padding:18px 20px;background-color:{c['surface_input']};border:1px solid {c['border_cobalt']};border-left:3px solid {c['volt']};border-radius:10px;">
      {staff_id_row}
      <div style="font-size:11px;line-height:16px;font-weight:700;letter-spacing:0.8px;text-transform:uppercase;color:{c['muted']};">Temporary Password</div>
      <div style="padding-top:8px;font-family:'Courier New',Courier,monospace;font-size:18px;line-height:26px;font-weight:700;color:{c['volt']};overflow-wrap:anywhere;word-break:break-word;">{temp_password}</div>
    </td>
  </tr>
</table>
<p style="margin:0 0 8px;font-size:13px;line-height:21px;color:{c['muted']};">Change this password immediately after signing in if prompted. Never share it or reuse it on another service.</p>
<p style="margin:0;font-size:13px;line-height:21px;color:{c['faint']};">If you were not expecting this account, contact your administrator before signing in.</p>'''
            id_line = f"Staff ID: {raw_staff_code}\n" if raw_staff_code else ""
            text_body = f"Welcome, {raw_name}.\n\nYour staff account has been created.\n{id_line}Temporary password: {raw_temp_password}\n\nChange this password after signing in if prompted. Never share it or reuse it on another service. If you were not expecting this account, contact your administrator before signing in."
            html_body = self._layout(
                preheader=f"Your {lab_name} staff account has been created.",
                title="Your staff account is ready",
                subtitle=f"Welcome to {lab_name}",
                badge="NEW ACCOUNT",
                badge_tone="cobalt",
                content=content,
                footer_note="This email contains a temporary sign-in credential. Store it securely.",
            )

        elif event_type == "refund_update":
            raw_amt = self._value(context, "refund_amount", "0.00")
            try:
                amt_fmt = f"{float(raw_amt):,.2f}"
            except (ValueError, TypeError):
                amt_fmt = self._escape(raw_amt)
            raw_r_status = self._value(context, "refund_status", "PENDING").upper()
            raw_ref_id = self._value(context, "refund_id") or self._value(context, "cashfree_order_id", "N/A")
            raw_utr = self._value(context, "bank_reference")
            raw_reason = self._value(context, "refund_reason")
            p_name = self._escape(raw_patient_name)
            p_code = self._escape(raw_patient_code or "N/A")
            ref_id_esc = self._escape(raw_ref_id)
            utr_esc = self._escape(raw_utr)
            reason_esc = self._escape(raw_reason)

            if raw_r_status in ("SUCCESS", "REFUNDED"):
                subject = f"Refund Successful (₹{amt_fmt}) | {lab_name}"
                badge_txt, badge_tone = "REFUND SUCCESS", "success"
                hero_title = "Your UPI refund is complete"
                status_label = "Completed & Credited"
                accent_color = c["success"]
                msg_body = f"Your refund of <strong style=\"color:{c['ink']};\">₹{amt_fmt}</strong> has been processed and completed by our payment gateway."
                footer_callout = "The refunded amount is credited to your original UPI / bank payment source."
            elif raw_r_status in ("FAILED", "CANCELLED"):
                subject = f"Refund Update (₹{amt_fmt}) | {lab_name}"
                badge_txt, badge_tone = f"REFUND {raw_r_status}", "danger"
                hero_title = f"Refund {raw_r_status.title()}"
                status_label = raw_r_status
                accent_color = c["danger"]
                msg_body = f"Your refund attempt of <strong style=\"color:{c['ink']};\">₹{amt_fmt}</strong> could not be completed ({self._escape(raw_r_status)})."
                footer_callout = "Your original payment balance has been restored on your laboratory record. Contact reception for assistance."
            else:
                subject = f"Refund Initiated (₹{amt_fmt}) | {lab_name}"
                badge_txt, badge_tone = "REFUND INITIATED", "warning"
                hero_title = "Your UPI refund has been initiated"
                status_label = "Initiated (Processing)"
                accent_color = c["warning"]
                msg_body = f"A refund of <strong style=\"color:{c['ink']};\">₹{amt_fmt}</strong> has been initiated and is being processed."
                footer_callout = "UPI refunds usually reflect in your bank account within 3–5 business days."

            utr_row = (
                f'<tr><td style="padding:11px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["muted"]};">Bank / UTR Ref</td>'
                f'<td align="right" style="padding:11px 16px;border-bottom:1px solid {c["border"]};font-family:\'Courier New\',Courier,monospace;font-size:13px;font-weight:700;color:{c["ink"]};">{utr_esc}</td></tr>'
                if utr_esc else ""
            )
            reason_row = (
                f'<tr><td style="padding:11px 16px;font-size:13px;color:{c["muted"]};">Reason</td>'
                f'<td align="right" style="padding:11px 16px;font-size:13px;color:{c["ink"]};">{reason_esc}</td></tr>'
                if reason_esc else ""
            )
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Hello {p_name},</p>
<p style="margin:0 0 18px;color:{c['body']};">{msg_body}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface_elevated']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{c['surface_elevated']};border:1px solid {c['border']};border-radius:10px;overflow:hidden;">
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Patient ID</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:13.5px;font-weight:700;color:{c['ink']};">{p_code}</td></tr>
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Refund Amount</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;font-weight:700;color:{accent_color};">₹{amt_fmt}</td></tr>
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Refund Reference</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:13px;color:{c['ink']};">{ref_id_esc}</td></tr>
  <tr><td style="padding:11px 16px;{'border-bottom:1px solid ' + c['border'] + ';' if reason_row else ''}font-size:13px;color:{c['muted']};">Status</td><td align="right" style="padding:11px 16px;{'border-bottom:1px solid ' + c['border'] + ';' if reason_row else ''}font-size:13px;font-weight:700;color:{accent_color};">{self._escape(status_label)}</td></tr>
  {utr_row}
  {reason_row}
</table>
{self._callout(footer_callout, tone="success" if raw_r_status in ("SUCCESS", "REFUNDED") else ("danger" if raw_r_status in ("FAILED", "CANCELLED") else "cobalt"))}'''
            html_body = self._layout(
                preheader=f"Refund update (₹{amt_fmt}): {status_label}",
                title=hero_title,
                subtitle="Payment Refund Notification",
                badge=badge_txt,
                badge_tone=badge_tone,
                content=content,
                footer_note=f"Automated refund update from {lab_name}.",
            )
            text_body = (
                f"Hello {raw_patient_name},\n\n"
                f"{hero_title} (₹{amt_fmt}) for Patient ID {raw_patient_code or 'N/A'}.\n"
                f"Refund Reference: {raw_ref_id}\nStatus: {status_label}\n"
                + (f"Bank / UTR Ref: {raw_utr}\n" if raw_utr else "")
                + (f"Reason: {raw_reason}\n" if raw_reason else "")
                + f"\n{footer_callout}"
            )

        elif event_type == "auto_refund_admin_alert":
            raw_amt = self._value(context, "refund_amount", "0.00")
            try:
                amt_fmt = f"{float(raw_amt):,.2f}"
            except (ValueError, TypeError):
                amt_fmt = self._escape(raw_amt)
            raw_r_status = self._value(context, "refund_status", "SUCCESS").upper()
            raw_order_id = self._value(context, "cashfree_order_id", "N/A")
            raw_txn_id = self._value(context, "cf_payment_id", "N/A")
            raw_ref_id = self._value(context, "refund_id") or "N/A"
            raw_cf_ref_id = self._value(context, "cf_refund_id")
            raw_utr = self._value(context, "bank_reference")
            raw_reason = self._value(context, "refund_reason", "Automatic 36h orphan payment refund")
            raw_error = self._value(context, "error_detail")
            raw_mobile = self._value(context, "mobile", "N/A")
            raw_ts = self._value(context, "timestamp_ist")
            auto_kind = self._value(context, "auto_refund_kind", "orphan").lower()
            is_overpay_kind = auto_kind == "overpayment"

            is_success = raw_r_status in ("SUCCESS", "REFUNDED")
            is_initiated = raw_r_status in ("INITIATED", "INITIATING", "PENDING", "ONHOLD")
            p_name = self._escape(raw_patient_name)
            p_code = self._escape(raw_patient_code)
            p_mobile = self._escape(raw_mobile)
            order_esc = self._escape(raw_order_id)
            txn_esc = self._escape(raw_txn_id)
            ref_esc = self._escape(raw_ref_id)
            cf_ref_esc = self._escape(raw_cf_ref_id)
            utr_esc = self._escape(raw_utr)
            reason_esc = self._escape(raw_reason)
            err_esc = self._escape(raw_error)
            ts_esc = self._escape(raw_ts)
            kind_phrase = "verified overpaid/duplicate UPI payment" if is_overpay_kind else "unlinked UPI payment"

            if is_success:
                subject = self._subject_value(
                    f"{'Overpayment ' if is_overpay_kind else ''}Auto-Refund Successful (₹{amt_fmt}) — {raw_order_id} | {lab_name}"
                )
                badge_txt, badge_tone = "AUTO-REFUND SUCCESS", "success"
                hero_title = "36h Overpayment Auto-Refund Completed" if is_overpay_kind else "36h Auto-Refund Completed"
                status_label = "REFUNDED (Settled)"
                accent_color = c["success"]
                intro_html = (
                    f"An automatic 36-hour {kind_phrase} refund of "
                    f"<strong style=\"color:{c['ink']};\">₹{amt_fmt}</strong> has been "
                    f"<strong style=\"color:{c['success']};\">COMPLETED</strong> on Cashfree."
                )
                callout_html = self._callout(
                    (
                        "A verified duplicate or excess Cashfree overpayment remained unadjusted for 36 hours, so the verified overpaid amount was automatically refunded to the customer's UPI source without modifying the active patient's settled balance."
                        if is_overpay_kind
                        else "No patient was registered against this Cashfree order within 36 hours, so the amount was automatically refunded to the patient's UPI source and recorded in Track Payments & Audit Log."
                    ),
                    tone="success",
                )
            elif is_initiated:
                subject = self._subject_value(
                    f"{'Overpayment ' if is_overpay_kind else ''}Auto-Refund Initiated (₹{amt_fmt}) — {raw_order_id} | {lab_name}"
                )
                badge_txt, badge_tone = "AUTO-REFUND INITIATED", "cobalt"
                hero_title = "36h Overpayment Auto-Refund Initiated" if is_overpay_kind else "36h Auto-Refund Initiated"
                status_label = f"INITIATED ({raw_r_status})"
                accent_color = c["blue_light"]
                intro_html = (
                    f"An automatic 36-hour {kind_phrase} refund of "
                    f"<strong style=\"color:{c['ink']};\">₹{amt_fmt}</strong> has been "
                    f"<strong style=\"color:{c['blue_light']};\">INITIATED</strong> on Cashfree and is awaiting bank settlement."
                )
                callout_html = self._callout(
                    (
                        "A verified duplicate or excess Cashfree overpayment remained unadjusted for 36 hours, so the automatic refund has been initiated on Cashfree without modifying the active patient's settled balance. Final settlement confirmation will follow once bank processing completes."
                        if is_overpay_kind
                        else "No patient was registered against this Cashfree order within 36 hours, so an automatic Cashfree refund has been initiated and logged in Track Payments. Final settlement confirmation will follow once bank processing completes."
                    ),
                    tone="cobalt",
                )
            else:
                subject = self._subject_value(
                    f"{'Overpayment ' if is_overpay_kind else ''}Auto-Refund Failed (₹{amt_fmt}) — {raw_order_id} | {lab_name}"
                )
                badge_txt, badge_tone = f"AUTO-REFUND {raw_r_status}", "danger"
                hero_title = "36h Overpayment Auto-Refund Failed — Action Required" if is_overpay_kind else "36h Auto-Refund Failed — Action Required"
                status_label = raw_r_status
                accent_color = c["danger"]
                intro_html = (
                    f"An automatic 36-hour {kind_phrase} refund of "
                    f"<strong style=\"color:{c['ink']};\">₹{amt_fmt}</strong> "
                    f"<strong style=\"color:{c['danger']};\">FAILED ({self._escape(raw_r_status)})</strong>."
                )
                callout_html = self._callout(
                    (
                        "Please review this flagged overpayment in Admin → Track Payments immediately and initiate a manual refund if verified."
                        if is_overpay_kind
                        else "Please review this transaction in Admin → Track Payments immediately and trigger a manual refund or link it if a patient registration exists."
                    ),
                    tone="danger",
                )

            extra_rows = ""
            if p_code:
                extra_rows += f'<tr><td style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["muted"]};">Patient Code</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-family:\'Courier New\',Courier,monospace;font-size:13px;font-weight:700;color:{c["ink"]};">{p_code}</td></tr>'
            if cf_ref_esc:
                extra_rows += f'<tr><td style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["muted"]};">Cashfree Refund ID</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-family:\'Courier New\',Courier,monospace;font-size:13px;color:{c["ink"]};">{cf_ref_esc}</td></tr>'
            if utr_esc:
                extra_rows += f'<tr><td style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["muted"]};">Bank / ARN / UTR Ref</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-family:\'Courier New\',Courier,monospace;font-size:13px;font-weight:700;color:{c["volt"]};">{utr_esc}</td></tr>'
            if ts_esc:
                extra_rows += f'<tr><td style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["muted"]};">Timestamp (IST)</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["ink"]};">{ts_esc}</td></tr>'
            if err_esc:
                extra_rows += f'<tr><td style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["muted"]};">Failure Detail</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["danger"]};">{err_esc}</td></tr>'

            content = f'''<p style="margin:0 0 14px;color:{c['body']};">{intro_html}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface_elevated']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{c['surface_elevated']};border:1px solid {c['border']};border-radius:10px;overflow:hidden;">
  <tr><td style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Patient / Customer</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;font-weight:700;color:{c['ink']};">{p_name} ({p_mobile})</td></tr>
  <tr><td style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Refund Amount</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;font-weight:700;color:{accent_color};">₹{amt_fmt}</td></tr>
  <tr><td style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Order Reference</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:13px;color:{c['ink']};">{order_esc}</td></tr>
  <tr><td style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Cashfree Payment ID</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:13px;color:{c['ink']};">{txn_esc}</td></tr>
  <tr><td style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Refund Reference</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:13px;color:{c['ink']};">{ref_esc}</td></tr>
  <tr><td style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Status</td><td align="right" style="padding:10px 16px;border-bottom:1px solid {c['border']};font-size:13px;font-weight:700;color:{accent_color};">{self._escape(status_label)}</td></tr>
  {extra_rows}
  <tr><td style="padding:10px 16px;font-size:13px;color:{c['muted']};">Reason</td><td align="right" style="padding:10px 16px;font-size:13px;color:{c['ink']};">{reason_esc}</td></tr>
</table>
{callout_html}'''
            html_body = self._layout(
                preheader=f"36h Auto-Refund {status_label}: ₹{amt_fmt} ({raw_order_id})",
                title=hero_title,
                subtitle="Automated Overpayment Refund Alert" if is_overpay_kind else "Automated Orphan-Payment Refund Alert",
                badge=badge_txt,
                badge_tone=badge_tone,
                content=content,
                footer_note=f"Internal Admin Alert — {lab_name}.",
            )
            text_body = (
                f"{hero_title}\n\n"
                f"Patient/Customer: {raw_patient_name} ({raw_mobile})\n"
                + (f"Patient Code: {raw_patient_code}\n" if raw_patient_code else "")
                + f"Amount: ₹{amt_fmt}\nOrder ID: {raw_order_id}\nCashfree Txn ID: {raw_txn_id}\n"
                f"Refund Ref: {raw_ref_id}\nStatus: {status_label}\n"
                + (f"Bank/UTR Ref: {raw_utr}\n" if raw_utr else "")
                + (f"Error: {raw_error}\n" if raw_error else "")
                + f"Reason: {raw_reason}\n"
            )

        elif event_type in ("report_ready", "report_released"):
            subject = f"Your diagnostic report is ready | {lab_name}"
            has_attachment = bool(context.get("attachment_bytes") and context.get("attachment_name"))
            if raw_patient_code:
                report_reference = f'''<tr>
  <td style="padding:13px 16px;border-bottom:1px solid {c['border']};font-size:13px;line-height:20px;color:{c['muted']};">Patient ID</td>
  <td align="right" style="padding:13px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;line-height:20px;font-weight:700;color:{c['ink']};">{patient_code}</td>
</tr>'''
            else:
                report_reference = ""
            if has_attachment:
                report_message = "Your official diagnostic report is attached to this email as a PDF document."
            else:
                report_message = "Your diagnostic report has been prepared. Please contact the laboratory reception to receive a copy."
            content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Dear {patient_name},</p>
<p style="margin:0 0 18px;color:{c['body']};">Your diagnostic test report has been finalized and is ready for review.</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface_elevated']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{c['surface_elevated']};border:1px solid {c['border']};border-radius:10px;overflow:hidden;">
  {report_reference}
  <tr>
    <td style="padding:13px 16px;font-size:13px;line-height:20px;color:{c['muted']};">Report Status</td>
    <td align="right" style="padding:13px 16px;">
      <span style="display:inline-block;padding:3px 10px;border-radius:999px;background-color:{c['success_bg']};border:1px solid {c['success_border']};font-size:12px;line-height:16px;font-weight:700;color:{c['success']};">● Ready</span>
    </td>
  </tr>
</table>
<p style="margin:0 0 12px;color:{c['body']};">{report_message}</p>
<p style="margin:0;font-size:13px;line-height:21px;color:{c['muted']};">Please keep your report private and share it only with your healthcare professional. If you received this email by mistake, contact the laboratory through a trusted channel.</p>'''
            attachment_text = "Your report PDF is attached to this email." if has_attachment else "Contact the laboratory reception to receive a copy of your report."
            text_body = f"Dear {raw_patient_name},\n\nYour diagnostic report is ready.\n" + (f"Patient ID: {raw_patient_code}\n" if raw_patient_code else "") + f"Status: Ready\n\n{attachment_text}\n\nPlease keep your report private and share it only with the appropriate healthcare professional. If you received this email by mistake, contact the laboratory through a trusted channel."
            html_body = self._layout(
                preheader="Your diagnostic report is ready.",
                title="Your report is ready",
                subtitle="Diagnostic laboratory report update",
                badge="REPORT READY",
                badge_tone="success",
                content=content,
                footer_note="Confidential: this message and any attached report are intended only for the recipient.",
            )

        elif event_type == "corporate_invoice":
            raw_inv = self._value(context, "invoice_number")
            raw_comp = self._value(context, "company_name", "Valued Organization")
            subject = self._subject_value(context.get("subject")) or f"Invoice {raw_inv} – {lab_name} | PathLab"
            if context.get("html_content"):
                html_body = str(context["html_content"])
            else:
                comp_name = self._escape(raw_comp)
                camp_name = self._escape(self._value(context, "camp_name", "Diagnostic Camp"))
                inv_no = self._escape(raw_inv)
                inv_date = self._escape(self._value(context, "invoice_date"))
                grand_tot = self._escape(self._value(context, "grand_total"))
                amt_paid = self._escape(self._value(context, "paid_amount"))
                due_amt = self._escape(self._value(context, "outstanding_amount"))
                due_date = self._escape(self._value(context, "due_date"))
                raw_pay_url = str(context.get("payment_link_url") or "").strip()
                pay_url_safe = self._escape(raw_pay_url) if raw_pay_url.startswith(("https://", "http://")) else ""
                pay_amt_safe = self._escape(self._value(context, "payment_link_amount") or self._value(context, "outstanding_amount"))
                pay_link_id = self._escape(self._value(context, "payment_link_id"))

                pay_cta_block = ""
                if pay_url_safe:
                    pay_cta_block = f'''<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface_elevated']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{c['surface_elevated']};border:1px solid {c['blue_light']};border-radius:10px;overflow:hidden;">
  <tr><td style="padding:16px 18px;">
    <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.06em;color:{c['blue_light']};margin-bottom:6px;">ONLINE PAYMENT GATEWAY · CASHFREE</div>
    <div style="font-size:15px;font-weight:700;color:{c['ink']};margin-bottom:8px;">Pay ₹{pay_amt_safe} Online Now</div>
    <p style="margin:0 0 14px;font-size:13px;line-height:20px;color:{c['muted']};">Use UPI, NEFT/IMPS, NetBanking, or Corporate Card via Cashfree. Your invoice status updates automatically upon payment.</p>
    <a href="{pay_url_safe}" target="_blank" rel="noopener noreferrer" style="display:inline-block;padding:11px 20px;background-color:{c['blue_light']};color:#ffffff;font-size:14px;font-weight:700;text-decoration:none;border-radius:8px;">Pay ₹{pay_amt_safe} via Cashfree &rarr;</a>
    <div style="margin-top:10px;font-size:11.5px;color:{c['muted']};word-break:break-all;">Direct Link{f' ({pay_link_id})' if pay_link_id else ''}: <a href="{pay_url_safe}" style="color:{c['blue_light']};">{pay_url_safe}</a></div>
  </td></tr>
</table>'''

                content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Dear {comp_name},</p>
<p style="margin:0 0 10px;color:{c['body']};">Greetings from {lab_name_html}.</p>
<p style="margin:0 0 18px;color:{c['body']};">Please find attached the commercial invoice for the diagnostic services provided during <strong style="color:{c['ink']};">{camp_name}</strong>.</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface_elevated']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{c['surface_elevated']};border:1px solid {c['border']};border-radius:10px;overflow:hidden;">
  <tr><td style="padding:12px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Invoice Number</td><td align="right" style="padding:12px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;font-weight:700;color:{c['blue_light']};">{inv_no}</td></tr>
  <tr><td style="padding:12px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Invoice Date</td><td align="right" style="padding:12px 16px;border-bottom:1px solid {c['border']};font-size:14px;color:{c['ink']};">{inv_date}</td></tr>
  <tr><td style="padding:12px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Total Invoice Amount</td><td align="right" style="padding:12px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;font-weight:700;color:{c['ink']};">₹{grand_tot}</td></tr>
  <tr><td style="padding:12px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Amount Paid</td><td align="right" style="padding:12px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;color:{c['success']};">₹{amt_paid}</td></tr>
  <tr><td style="padding:12px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Outstanding Balance</td><td align="right" style="padding:12px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:15px;font-weight:700;color:{c['volt']};">₹{due_amt}</td></tr>
  <tr><td style="padding:12px 16px;font-size:13px;color:{c['muted']};">Due Date</td><td align="right" style="padding:12px 16px;font-size:14px;font-weight:700;color:{c['ink']};">{due_date}</td></tr>
</table>
{pay_cta_block}
<p style="margin:0 0 10px;color:{c['body']};">Kindly review the attached invoice PDF and arrange payment as per the agreed terms.</p>
<p style="margin:0 0 12px;font-size:13px;line-height:21px;color:{c['muted']};">For any clarification or assistance, please contact our accounts department.</p>
<div style="padding:10px 14px;background-color:{c['surface_input']};border:1px solid {c['border']};border-radius:8px;font-size:12px;line-height:18px;color:{c['muted']};">This is a <strong style="color:{c['ink']};">computer-generated bill</strong>. No physical signature or stamp is required.</div>'''
                html_body = self._layout(
                    preheader=f"Invoice {inv_no} from {lab_name}.",
                    title=f"Tax Invoice {inv_no}",
                    subtitle="Corporate & Institutional Billing",
                    badge="INVOICE",
                    badge_tone="cobalt",
                    content=content,
                    footer_note=f"Computer-generated official invoice from {lab_name}. No physical signature required.",
                )

            text_body = context.get("text_content") or f"Dear {raw_comp},\n\nPlease find attached the invoice for diagnostic services.\nInvoice Number: {raw_inv}\nTotal: ₹{self._value(context, 'grand_total')}\nAmount Paid: ₹{self._value(context, 'paid_amount')}\nOutstanding Amount: ₹{self._value(context, 'outstanding_amount')}\nDue Date: {self._value(context, 'due_date')}\n\nKindly review and arrange payment.\n\nNote: This is a computer-generated bill. No physical signature or stamp is required.\n\nAccounts Department — {lab_name}"

        elif event_type == "corporate_payment_success":
            raw_inv = self._value(context, "invoice_number")
            raw_comp = self._value(context, "company_name", "Valued Organization")
            raw_amt_now = self._value(context, "payment_amount")
            is_fully_paid = bool(context.get("is_fully_paid"))
            default_subj = (
                f"Payment Confirmed · Paid Tax Invoice & Receipt {raw_inv} – {lab_name}"
                if is_fully_paid
                else f"Payment Received (₹{raw_amt_now}) · Updated Invoice {raw_inv} – {lab_name}"
            )
            subject = self._subject_value(context.get("subject")) or default_subj

            if context.get("html_content"):
                html_body = str(context["html_content"])
            else:
                comp_name = self._escape(raw_comp)
                camp_name = self._escape(self._value(context, "camp_name", "Corporate Diagnostic Services"))
                inv_no = self._escape(raw_inv)
                amt_now = self._escape(raw_amt_now)
                pay_mode = self._escape(self._value(context, "payment_mode_label", "Online Payment"))
                pay_date = self._escape(self._value(context, "payment_date_display"))
                utr_ref = self._escape(self._value(context, "bank_reference"))
                grand_tot = self._escape(self._value(context, "grand_total"))
                total_paid = self._escape(self._value(context, "paid_amount"))
                due_amt = self._escape(self._value(context, "outstanding_amount"))
                att_name = self._escape(self._value(context, "attachment_name"))

                utr_row = (
                    f'<tr><td style="padding:11px 16px;border-bottom:1px solid {c["border"]};font-size:13px;color:{c["muted"]};">Bank / UTR Reference</td>'
                    f'<td align="right" style="padding:11px 16px;border-bottom:1px solid {c["border"]};font-family:\'Courier New\',Courier,monospace;font-size:13px;font-weight:700;color:{c["ink"]};">{utr_ref}</td></tr>'
                    if utr_ref else ""
                )
                balance_color = c["success"] if is_fully_paid else c["warning"]
                balance_text = f"₹{due_amt} (Settled in Full)" if is_fully_paid else f"₹{due_amt}"
                intro_copy = (
                    f"We confirm with thanks that your payment of <strong style=\"color:{c['ink']};\">₹{amt_now}</strong> has been received and Invoice <strong style=\"color:{c['ink']};\">{inv_no}</strong> is now <strong style=\"color:{c['success']};\">FULLY PAID</strong>."
                    if is_fully_paid
                    else f"We confirm with thanks that your payment of <strong style=\"color:{c['ink']};\">₹{amt_now}</strong> against Invoice <strong style=\"color:{c['ink']};\">{inv_no}</strong> has been received and credited."
                )

                content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Dear {comp_name},</p>
<p style="margin:0 0 18px;color:{c['body']};">{intro_copy}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['success_bg']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{c['success_bg']};border:1px solid {c['success_border']};border-radius:10px;overflow:hidden;">
  <tr><td style="padding:16px 20px;">
    <div style="font-size:11px;font-weight:700;letter-spacing:0.8px;text-transform:uppercase;color:{c['success']};">Payment Confirmed</div>
    <div style="margin-top:4px;font-family:'Courier New',Courier,monospace;font-size:24px;line-height:30px;font-weight:800;color:{c['ink']};">₹{amt_now}</div>
    <div style="margin-top:4px;font-size:13px;color:{c['body']};">{pay_mode} · {camp_name}</div>
  </td></tr>
</table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface_elevated']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{c['surface_elevated']};border:1px solid {c['border']};border-radius:10px;overflow:hidden;">
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Invoice Number</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;font-weight:700;color:{c['blue_light']};">{inv_no}</td></tr>
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Amount Received</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:14px;font-weight:700;color:{c['success']};">₹{amt_now}</td></tr>
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Payment Mode</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13.5px;color:{c['ink']};">{pay_mode}</td></tr>
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Payment Date</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13.5px;color:{c['ink']};">{pay_date}</td></tr>
  {utr_row}
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Invoice Grand Total</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:13.5px;color:{c['ink']};">₹{grand_tot}</td></tr>
  <tr><td style="padding:11px 16px;border-bottom:1px solid {c['border']};font-size:13px;color:{c['muted']};">Total Paid to Date</td><td align="right" style="padding:11px 16px;border-bottom:1px solid {c['border']};font-family:'Courier New',Courier,monospace;font-size:13.5px;color:{c['ink']};">₹{total_paid}</td></tr>
  <tr><td style="padding:11px 16px;font-size:13px;color:{c['muted']};">Outstanding Balance</td><td align="right" style="padding:11px 16px;font-family:'Courier New',Courier,monospace;font-size:14px;font-weight:700;color:{balance_color};">{balance_text}</td></tr>
</table>
<p style="margin:0 0 12px;color:{c['body']};">{'Your updated Paid Tax Invoice & Payment Receipt PDF' + (f' ({att_name})' if att_name else '') + ' is attached to this email for your financial records.' if att_name else 'Your updated invoice ledger has been synchronized.'}</p>
<div style="padding:10px 14px;background-color:{c['surface_input']};border:1px solid {c['border']};border-radius:8px;font-size:12px;line-height:18px;color:{c['muted']};">This is a <strong style="color:{c['ink']};">computer-generated payment receipt</strong>. No physical signature or stamp is required.</div>'''

                html_body = self._layout(
                    preheader=f"Payment of ₹{raw_amt_now} confirmed for Invoice {raw_inv}.",
                    title="Payment Received & Confirmed" if is_fully_paid else "Partial Payment Received",
                    subtitle=f"Corporate Billing · {raw_inv}",
                    badge="PAID IN FULL" if is_fully_paid else "PAYMENT RECEIVED",
                    badge_tone="success",
                    content=content,
                    footer_note=f"Official automated payment confirmation from {lab_name}.",
                )

            text_body = context.get("text_content") or (
                f"Dear {raw_comp},\n\n"
                f"Payment of ₹{raw_amt_now} has been received for Invoice {raw_inv}.\n"
                f"Total Paid to Date: ₹{self._value(context, 'paid_amount')}\n"
                f"Remaining Balance: ₹{self._value(context, 'outstanding_amount')}\n"
                f"Please find the updated invoice PDF attached.\n\n"
                f"Accounts Department — {lab_name}"
            )

        else:
            if event_type in ("corporate_refund_initiated", "corporate_refund_success", "corporate_refund_failed"):
                raw_inv = self._value(context, "invoice_number", "INVOICE")
                raw_comp = self._value(context, "company_name", "Valued Organization")
                raw_ref_amt = self._value(context, "refund_amount", "0.00")
                raw_orig_amt = self._value(context, "original_amount", "0.00")
                raw_refund_id = self._value(context, "refund_reference", "N/A")
                raw_cf_pay = self._value(context, "payment_reference", "N/A")
                raw_utr = self._value(context, "bank_reference")
                raw_reason = self._value(context, "refund_reason", "Corporate billing adjustment")
                raw_ts = self._value(context, "timestamp_display")
                raw_inv_date = self._value(context, "invoice_date_display", "-")
                raw_balance = self._value(context, "outstanding_amount", "0.00")
                raw_inv_status = self._value(context, "invoice_status", "-")
                raw_ref_status = self._value(context, "refund_status", "").upper()

                comp_name = self._escape(raw_comp)
                inv_no = self._escape(raw_inv)
                ref_amt = self._escape(raw_ref_amt)
                orig_amt = self._escape(raw_orig_amt)
                refund_ref = self._escape(raw_refund_id)
                pay_ref = self._escape(raw_cf_pay)
                utr_ref = self._escape(raw_utr)
                reason_esc = self._escape(raw_reason)
                ts_esc = self._escape(raw_ts)
                inv_date_esc = self._escape(raw_inv_date)
                balance_esc = self._escape(raw_balance)
                inv_status_esc = self._escape(raw_inv_status)
                ref_status_esc = self._escape(raw_ref_status)

                def _kv_row(label: str, val: str, *, mono: bool = False, val_color: str = c["ink"], last: bool = False) -> str:
                    bd = "" if last else f"border-bottom:1px solid {c['border']};"
                    ff = "font-family:'Courier New',Courier,monospace;font-weight:700;" if mono else ""
                    return (
                        f'<tr><td style="padding:11px 16px;{bd}font-size:13px;color:{c["muted"]};">{label}</td>'
                        f'<td align="right" style="padding:11px 16px;{bd}{ff}font-size:13.5px;color:{val_color};overflow-wrap:anywhere;">{val}</td></tr>'
                    )

                if event_type == "corporate_refund_initiated":
                    default_subj = f"Corporate Refund Initiated — Invoice {raw_inv} | {lab_name.upper()}"
                    banner_bg, banner_bd, banner_fg = c["warning_bg"], c["warning_border"], c["warning"]
                    banner_label = "Refund Initiated"
                    badge_txt, badge_tone = "REFUND INITIATED", "warning"
                    hero_title = "Corporate Refund Initiated"
                    intro = (
                        f"A refund of <strong style=\"color:{c['ink']};\">₹{ref_amt}</strong> against Invoice "
                        f"<strong style=\"color:{c['ink']};\">{inv_no}</strong> has been initiated via Cashfree."
                    )
                    rows_html = "".join([
                        _kv_row("Organization", comp_name),
                        _kv_row("Invoice Number", inv_no, mono=True, val_color=c["blue_light"]),
                        _kv_row("Invoice Date", inv_date_esc),
                        _kv_row("Refund Amount", f"₹{ref_amt}", mono=True, val_color=c["warning"]),
                        _kv_row("Original Payment Amount", f"₹{orig_amt}", mono=True),
                        _kv_row("Cashfree Payment / Order Ref", pay_ref, mono=True),
                        _kv_row("Cashfree Refund Reference", refund_ref, mono=True),
                        _kv_row("Refund Reason", reason_esc),
                        _kv_row("Initiated At", ts_esc),
                        _kv_row("Expected Processing Timeline", "5–7 business days to original source"),
                        _kv_row("Updated Invoice Balance", f"₹{balance_esc} ({inv_status_esc})", mono=True, last=True),
                    ])
                    callout_html = self._callout(
                        "Your refund request is now processing with the payment gateway. You will receive another automated email confirmation once the funds settle.",
                        tone="warning",
                    )
                    preheader = f"Corporate refund of ₹{raw_ref_amt} initiated for Invoice {raw_inv}."
                elif event_type == "corporate_refund_success":
                    default_subj = f"Corporate Refund Successful — Invoice {raw_inv} | {lab_name.upper()}"
                    banner_bg, banner_bd, banner_fg = c["success_bg"], c["success_border"], c["success"]
                    banner_label = "Refund Completed"
                    badge_txt, badge_tone = "REFUND SUCCESSFUL", "success"
                    hero_title = "Corporate Refund Successful"
                    intro = (
                        f"The refund of <strong style=\"color:{c['ink']};\">₹{ref_amt}</strong> for Invoice "
                        f"<strong style=\"color:{c['ink']};\">{inv_no}</strong> has been <strong style=\"color:{c['success']};\">SETTLED</strong>."
                    )
                    rows_list = [
                        _kv_row("Organization", comp_name),
                        _kv_row("Invoice Number", inv_no, mono=True, val_color=c["blue_light"]),
                        _kv_row("Refund Amount", f"₹{ref_amt}", mono=True, val_color=c["success"]),
                        _kv_row("Cashfree Refund Reference", refund_ref, mono=True),
                        _kv_row("Cashfree Payment / Order Ref", pay_ref, mono=True),
                    ]
                    if utr_ref:
                        rows_list.append(_kv_row("Bank / ARN / UTR Reference", utr_ref, mono=True, val_color=c["volt"]))
                    rows_list.extend([
                        _kv_row("Completed At", ts_esc),
                        _kv_row("Refund Status", ref_status_esc or "SUCCESS", mono=True, val_color=c["success"]),
                        _kv_row("Updated Invoice Balance", f"₹{balance_esc} ({inv_status_esc})", mono=True, last=True),
                    ])
                    rows_html = "".join(rows_list)
                    callout_html = self._callout(
                        "This refund has been marked complete in Cashfree and our corporate billing ledger. Credit reflection depends on your issuing bank's settlement cycle.",
                        tone="success",
                    )
                    preheader = f"Corporate refund of ₹{raw_ref_amt} completed for Invoice {raw_inv}."
                else:
                    default_subj = f"Corporate Refund Update — Invoice {raw_inv} | {lab_name.upper()}"
                    banner_bg, banner_bd, banner_fg = c["danger_bg"], c["danger_border"], c["danger"]
                    banner_label = f"Refund {ref_status_esc or 'FAILED'}"
                    badge_txt, badge_tone = "REFUND FAILED", "danger"
                    hero_title = "Corporate Refund Update"
                    intro = (
                        f"The refund attempt of <strong style=\"color:{c['ink']};\">₹{ref_amt}</strong> for Invoice "
                        f"<strong style=\"color:{c['ink']};\">{inv_no}</strong> could not be completed ({ref_status_esc or 'FAILED'})."
                    )
                    rows_html = "".join([
                        _kv_row("Organization", comp_name),
                        _kv_row("Invoice Number", inv_no, mono=True, val_color=c["blue_light"]),
                        _kv_row("Attempted Refund Amount", f"₹{ref_amt}", mono=True, val_color=c["danger"]),
                        _kv_row("Cashfree Refund Reference", refund_ref, mono=True),
                        _kv_row("Cashfree Payment / Order Ref", pay_ref, mono=True),
                        _kv_row("Gateway Status", ref_status_esc or "FAILED", mono=True, val_color=c["danger"]),
                        _kv_row("Updated At", ts_esc),
                        _kv_row("Restored Invoice Balance", f"₹{balance_esc} ({inv_status_esc})", mono=True, last=True),
                    ])
                    callout_html = self._callout(
                        "Because this refund did not settle, the payment remains applied to your invoice ledger. Our Accounts Team can assist or re-initiate the refund if needed.",
                        tone="danger",
                    )
                    preheader = f"Update on corporate refund for Invoice {raw_inv}: {raw_ref_status or 'FAILED'}."

                subject = self._subject_value(context.get("subject")) or default_subj
                if context.get("html_content"):
                    html_body = str(context["html_content"])
                else:
                    content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Dear {comp_name},</p>
<p style="margin:0 0 18px;color:{c['body']};">{intro}</p>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{banner_bg}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 18px;background-color:{banner_bg};border:1px solid {banner_bd};border-radius:10px;overflow:hidden;">
  <tr><td style="padding:16px 20px;">
    <div style="font-size:11px;font-weight:700;letter-spacing:0.8px;text-transform:uppercase;color:{banner_fg};">{banner_label}</div>
    <div style="margin-top:4px;font-family:'Courier New',Courier,monospace;font-size:24px;line-height:30px;font-weight:800;color:{c['ink']};">₹{ref_amt}</div>
    <div style="margin-top:4px;font-size:13px;color:{c['body']};">Invoice {inv_no} · Ref {refund_ref}</div>
  </td></tr>
</table>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" bgcolor="{c['surface_elevated']}" style="width:100%;border-collapse:separate;border-spacing:0;margin:0 0 12px;background-color:{c['surface_elevated']};border:1px solid {c['border']};border-radius:10px;overflow:hidden;">
  {rows_html}
</table>
{callout_html}'''
                    html_body = self._layout(
                        preheader=preheader,
                        title=hero_title,
                        subtitle=f"Corporate Billing · {raw_inv}",
                        badge=badge_txt,
                        badge_tone=badge_tone,
                        content=content,
                        footer_note=f"Official automated refund notification from {lab_name}.",
                    )
                text_body = context.get("text_content") or (
                    f"Dear {raw_comp},\n\n{hero_title} for Invoice {raw_inv} — ₹{raw_ref_amt}.\n"
                    f"Refund Reference: {raw_refund_id}\nStatus: {raw_ref_status or hero_title}\n"
                    f"Updated Invoice Balance: ₹{raw_balance} ({raw_inv_status})\n"
                )
            else:
                # Do not expose arbitrary context values in generic notification emails.
                subject = f"A notification from {lab_name}"
                content = f'''<p style="margin:0 0 8px;font-size:16px;font-weight:700;color:{c['ink']};">Hello {name},</p>
<p style="margin:0;color:{c['body']};">You have received a notification from {lab_name_html}. If action is needed, sign in through your usual trusted application entry point.</p>'''
                text_body = f"Hello {raw_name},\n\nYou have received a notification from {lab_name}. If action is needed, sign in through your usual trusted application entry point."
                html_body = self._layout(
                    preheader=f"A notification from {lab_name}.",
                    title="You have a notification",
                    subtitle="System alert",
                    badge="NOTICE",
                    badge_tone="cobalt",
                    content=content,
                )

        text_body = text_body.rstrip() + f"\n\nThis is an automated message from {lab_name}.\nDO NOT REPLY TO THIS EMAIL."
        return subject, html_body, text_body

    def send(self, event_type: str, recipient_email: str, context: Dict[str, Any]) -> bool:
        try:
            target_email = str((context or {}).get("email") or recipient_email or "").strip()
            if not target_email or "@" not in target_email:
                return False

            # --- BREVO CONFIG CHECK ---
            if not settings.BREVO_API_KEY:
                print("  [BREVO WARNING] Brevo API Key not configured — settings.BREVO_API_KEY is empty")
                logger.warning("Brevo API Key not configured — skipping notification")
                return False

            # --- COMMENTED OUT SMTP CONFIGURATION (DO NOT REMOVE) ---
            # if not settings.MAIL_USERNAME or not settings.MAIL_PASSWORD:
            #     print("  [MAIL WARNING] Email not configured — settings.MAIL_USERNAME or settings.MAIL_PASSWORD is empty")
            #     logger.warning("Email not configured — skipping notification")
            #     return False
            #
            # import smtplib
            # from email.mime.text import MIMEText
            # from email.mime.multipart import MIMEMultipart
            # from email.mime.base import MIMEBase
            # from email import encoders
            # --------------------------------------------------------

            subject, html_body, text_body = self._render_template(event_type, context or {})

            attachment_bytes = context.get("attachment_bytes")
            attachment_name  = context.get("attachment_name")

            # --- COMMENTED OUT SMTP EMAIL CONSTRUCTION (DO NOT REMOVE) ---
            # if attachment_bytes and attachment_name:
            #     msg = MIMEMultipart("mixed")
            #     html_part = MIMEMultipart("alternative")
            #     html_body = body_map.get(event_type, f"<p>{context}</p>")
            #     html_part.attach(MIMEText(html_body, "html"))
            #     msg.attach(html_part)
            #
            #     # Attach the PDF
            #     part = MIMEBase("application", "pdf")
            #     part.set_payload(attachment_bytes)
            #     encoders.encode_base64(part)
            #     part.add_header(
            #         "Content-Disposition",
            #         "attachment",
            #         filename=attachment_name,
            #     )
            #     msg.attach(part)
            # else:
            #     msg = MIMEMultipart("alternative")
            #     html_body = body_map.get(event_type, f"<p>{context}</p>")
            #     msg.attach(MIMEText(html_body, "html"))
            #
            # msg["Subject"] = subject_map.get(event_type, "Notification from Akriti Diagnostics")
            # msg["From"] = f"{settings.MAIL_FROM_NAME} <{settings.MAIL_FROM}>"
            # msg["To"] = recipient_email
            #
            # with smtplib.SMTP(settings.MAIL_SERVER, settings.MAIL_PORT, timeout=10.0) as server:
            #     server.ehlo()
            #     if settings.MAIL_TLS:
            #         server.starttls()
            #     server.login(settings.MAIL_USERNAME, settings.MAIL_PASSWORD)
            #     server.sendmail(settings.MAIL_FROM, recipient_email, msg.as_string())
            # -------------------------------------------------------------

            # --- ACTIVE BREVO TRANSACTIONAL EMAIL REST CLIENT IMPLEMENTATION ---

            payload = {
                "sender": {
                    "name": self._lab_brand()[0] or settings.MAIL_FROM_NAME,
                    "email": settings.MAIL_FROM
                },
                "to": [
                    {
                        "email": target_email
                    }
                ],
                "subject": subject,
                "htmlContent": html_body,
                "textContent": text_body
            }

            if context.get("cc"):
                cc_list = [e.strip() for e in str(context["cc"]).split(",") if e.strip() and "@" in e and "\n" not in e and "\r" not in e]
                if cc_list:
                    payload["cc"] = [{"email": e} for e in cc_list]

            if context.get("bcc"):
                bcc_list = [e.strip() for e in str(context["bcc"]).split(",") if e.strip() and "@" in e and "\n" not in e and "\r" not in e]
                if bcc_list:
                    payload["bcc"] = [{"email": e} for e in bcc_list]

            if attachment_bytes and attachment_name:
                attachment_content = base64.b64encode(attachment_bytes).decode("utf-8")
                payload["attachment"] = [
                    {
                        "name": attachment_name,
                        "content": attachment_content
                    }
                ]

            headers = {
                "api-key": settings.BREVO_API_KEY,
                "Content-Type": "application/json",
                "Accept": "application/json"
            }

            req = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email",
                data=json.dumps(payload).encode("utf-8"),
                headers=headers,
                method="POST"
            )

            with urllib.request.urlopen(req, timeout=10.0) as response:
                resp_data = response.read().decode("utf-8")
                logger.info(f"Brevo API response: {resp_data}")

            print(f"  [BREVO OK] Email sent successfully via Brevo API: {event_type} -> {recipient_email}")
            logger.info(f"Email sent via Brevo API: {event_type} -> {recipient_email}")
            return True

        except urllib.error.HTTPError as he:
            try:
                err_body = he.read().decode("utf-8")
            except Exception:
                err_body = "Could not read error body"
            print(f"  [BREVO HTTP ERROR] Code: {he.code}, Detail: {err_body}")
            logger.error(f"Brevo HTTP Error: {he.code} - {err_body}")
            return False
        except Exception as e:
            import traceback
            traceback.print_exc()
            print(f"  [BREVO ERROR] Email send failed: {e}")
            logger.error(f"Email send failed via Brevo API: {e}")
            return False


class WhatsAppProvider(NotificationProvider):
    @staticmethod
    def _format_payment_mode_label(mode: Any) -> str:
        raw = str(mode or "").strip().lower()
        mapping = {
            "qr": "UPI (Cashfree)",
            "upi": "UPI",
            "cash": "Cash",
            "card": "Card",
            "credit": "Credit / Due",
            "due": "Credit / Due",
        }
        return mapping.get(raw, raw.upper() if raw else "Paid")

    @staticmethod
    def _format_sample_status_label(status: Any) -> str:
        raw = str(status or "").strip().lower()
        mapping = {
            "sample_collected": "Sample Collected",
            "processing": "Under Lab Analysis",
            "in_progress": "Under Lab Analysis",
            "sent_to_franchise": "Dispatched to Reference Lab",
            "partial_release": "Partial Report Available",
            "report_ready": "Report Ready",
            "cancelled": "Cancelled",
        }
        return mapping.get(raw, raw.replace("_", " ").title() if raw else "Updated")

    def _build_whatsapp_message(self, event_type: str, context: Dict[str, Any]) -> str:
        from backend.app.core.lab_settings import get_effective_lab_settings
        lab_name = get_effective_lab_settings().get("lab_name") or settings.LAB_NAME or "Akriti Diagnostics Center"
        patient_name = context.get("patient_name", "Patient")
        patient_code = context.get("patient_code", "")
        clean_mobile = "".join(filter(str.isdigit, str(context.get("mobile", ""))))
        age = context.get("age", "")
        age_str = f"• Age: *{age} yrs*\n" if age else ""
        reg_date = context.get("registered_date", "")
        date_str = f"• Registered Date: *{reg_date}*\n" if reg_date else ""
        divider = "──────────────────────"

        if event_type == "report_ready":
            due_val = 0.0
            try:
                due_val = float(context.get("due_amount") or 0)
            except (ValueError, TypeError):
                due_val = 0.0
            due_note = (
                f"\n💳 *Pending Balance:* *₹{due_val:,.2f}* _(Kindly clear dues before report collection)_\n"
                if due_val > 0 else ""
            )
            return (
                f"🏥 *{lab_name}*\n"
                f"_Diagnostic Report Ready_\n"
                f"{divider}\n\n"
                f"Dear *{patient_name}*,\n"
                f"Your diagnostic test report has been verified and is now *READY*.\n\n"
                f"📋 *Patient Details*\n"
                f"• Patient ID: `{patient_code}`\n"
                f"• Name: *{patient_name}*\n"
                f"{age_str}"
                f"{date_str}"
                f"{due_note}\n"
                f"📄 *Report Collection*\n"
                f"Please collect your printed copy from our lab reception desk or contact our staff for digital PDF delivery.\n\n"
                f"_Thank you for choosing {lab_name}!_"
            )

        elif event_type == "patient_registered":
            mobile_no = context.get("mobile", clean_mobile)
            total_amt = context.get("total_amount")
            disc_amt = context.get("discount_amount", 0.0)
            final_amt = context.get("final_amount") or context.get("net_amount")
            paid_amt = context.get("amount_paid") or context.get("paid_amount")
            due_amt = context.get("due_amount")
            payment_mode = context.get("payment_mode")
            cf_payment_id = context.get("cf_payment_id")
            cashfree_order_id = context.get("cashfree_order_id")
            bank_reference = context.get("bank_reference")

            billing_lines = ""
            if total_amt is not None:
                try:
                    tot_val = float(total_amt)
                    disc_val = float(disc_amt) if disc_amt is not None else 0.0
                    net_val = float(final_amt) if final_amt is not None else max(0.0, tot_val - disc_val)
                    paid_val = float(paid_amt) if paid_amt is not None else 0.0
                    due_val = float(due_amt) if due_amt is not None else max(0.0, net_val - paid_val)

                    billing_lines = f"\n💰 *Billing Summary*\n• Total Bill: *₹{tot_val:,.2f}*\n"
                    if disc_val > 0:
                        billing_lines += f"• Discount: *₹{disc_val:,.2f}*\n"
                        billing_lines += f"• Net Payable: *₹{net_val:,.2f}*\n"
                    if paid_val > 0:
                        mode_label = self._format_payment_mode_label(payment_mode) if payment_mode else ""
                        mode_suffix = f" _({mode_label})_" if mode_label else ""
                        billing_lines += f"• Amount Paid: *₹{paid_val:,.2f}*{mode_suffix}\n"
                    if due_val > 0:
                        billing_lines += f"• Balance Due: *₹{due_val:,.2f}*\n"
                    else:
                        billing_lines += "• Balance Due: *₹0.00 (Paid in Full)*\n"
                except (ValueError, TypeError):
                    pass

            upi_lines = ""
            if bank_reference:
                upi_lines = (
                    "\n💳 *UPI Payment Reference*\n"
                    f"• Bank / UTR Ref: `{bank_reference}`\n"
                )

            return (
                f"🏥 *{lab_name}*\n"
                f"_Registration & Billing Receipt_\n"
                f"{divider}\n\n"
                f"Hello *{patient_name}*,\n"
                f"Your lab registration is confirmed.\n\n"
                f"📋 *Patient Details*\n"
                f"• Patient ID: `{patient_code}`\n"
                f"• Name: *{patient_name}*\n"
                f"• Mobile: *{mobile_no}*\n"
                f"{age_str}"
                f"{date_str}"
                f"{billing_lines}"
                f"{upi_lines}\n"
                f"📲 We will notify you here on WhatsApp as soon as your diagnostic report is ready.\n\n"
                f"_Thank you for trusting {lab_name}!_"
            )

        elif event_type == "payment_receipt":
            paid_now = context.get("paid_now") or context.get("amount_paid") or 0
            total_paid = context.get("total_paid")
            due_amt = context.get("due_amount", 0)
            cf_payment_id = context.get("cf_payment_id")
            cashfree_order_id = context.get("cashfree_order_id")
            bank_reference = context.get("bank_reference")
            paid_at_str = context.get("paid_at_str")

            try:
                paid_now_f = float(paid_now or 0)
                due_f = float(due_amt or 0)
            except (ValueError, TypeError):
                paid_now_f = 0.0
                due_f = 0.0

            pay_lines = [f"• Paid Now: *₹{paid_now_f:,.2f}* _(UPI)_"]
            if total_paid is not None:
                try:
                    pay_lines.append(f"• Total Paid: *₹{float(total_paid):,.2f}*")
                except (ValueError, TypeError):
                    pass
            pay_lines.append(
                f"• Remaining Due: *₹{due_f:,.2f}*" if due_f > 0 else "• Remaining Due: *₹0.00 (Paid in Full)*"
            )

            tx_rows = []
            if bank_reference:
                tx_rows.append(f"• Bank / UTR Ref: `{bank_reference}`")
            if paid_at_str:
                tx_rows.append(f"• Payment Time: *{paid_at_str}*")
            tx_block = ("\n💳 *Payment Reference*\n" + "\n".join(tx_rows) + "\n") if tx_rows else ""

            return (
                f"🏥 *{lab_name}*\n"
                f"_UPI Payment Confirmation_\n"
                f"{divider}\n\n"
                f"Hello *{patient_name}*,\n"
                f"We have received your online UPI payment. Here is your official receipt:\n\n"
                f"📋 *Patient Details*\n"
                f"• Patient ID: `{patient_code}`\n"
                f"• Name: *{patient_name}*\n\n"
                f"💰 *Payment Summary*\n"
                + "\n".join(pay_lines) + "\n"
                + f"{tx_block}\n"
                f"_Thank you for choosing {lab_name}!_"
            )

        elif event_type == "refund_update":
            try:
                refund_amt_f = float(context.get("refund_amount") or 0)
            except (ValueError, TypeError):
                refund_amt_f = 0.0
            refund_status = str(context.get("refund_status") or "PENDING").upper()
            is_done = refund_status in ("SUCCESS", "REFUNDED")
            is_fail = refund_status in ("FAILED", "CANCELLED")
            headline = "completed & credited" if is_done else ("failed / cancelled" if is_fail else "initiated")
            status_label = "Completed (Credited)" if is_done else (f"Failed ({refund_status})" if is_fail else "Initiated (Processing)")
            bank_reference = context.get("bank_reference")
            reason = context.get("refund_reason")

            ref_rows = [
                f"• Refund Amount: *₹{refund_amt_f:,.2f}*",
                f"• Status: *{status_label}*",
            ]
            if bank_reference:
                ref_rows.append(f"• Bank / UTR Ref: `{bank_reference}`")
            if reason:
                ref_rows.append(f"• Note: _{reason}_")

            timeline_note = (
                "The refund has been processed to your original UPI source."
                if is_done
                else (
                    "Refund could not complete automatically; our billing team has been notified and will assist you shortly."
                    if is_fail
                    else "UPI refunds usually reflect in your bank account within 3–5 business days."
                )
            )
            return (
                f"🏥 *{lab_name}*\n"
                f"_Payment Refund Update_\n"
                f"{divider}\n\n"
                f"Hello *{patient_name}*,\n"
                f"Your UPI refund has been *{headline}*.\n\n"
                f"📋 *Patient Details*\n"
                f"• Patient ID: `{patient_code}`\n"
                f"• Name: *{patient_name}*\n\n"
                f"↩️ *Refund Details*\n"
                + "\n".join(ref_rows) + "\n\n"
                f"ℹ️ _{timeline_note}_\n\n"
                f"_Thank you for your patience — {lab_name}._"
            )

        elif event_type == "corporate_refund_update":
            try:
                refund_amt_f = float(context.get("refund_amount") or 0)
            except (ValueError, TypeError):
                refund_amt_f = 0.0
            refund_status = str(context.get("refund_status") or "PENDING").upper()
            is_done = refund_status in ("SUCCESS", "REFUNDED")
            is_fail = refund_status in ("FAILED", "CANCELLED")
            headline = "completed & credited" if is_done else ("failed/cancelled" if is_fail else "initiated")
            status_label = "Completed (Credited)" if is_done else (refund_status if is_fail else "Initiated (Processing)")
            company_name = context.get("company_name") or "Corporate Client"
            inv_num = context.get("invoice_number") or "INVOICE"
            bank_reference = context.get("bank_reference")
            reason = context.get("refund_reason")
            ref_rows = [
                f"• Invoice: `{inv_num}`",
                f"• Refund Amount: *₹{refund_amt_f:,.2f}*",
                f"• Status: *{status_label}*",
            ]
            if context.get("refund_id"):
                ref_rows.append(f"• Refund Ref: `{context.get('refund_id')}`")
            if bank_reference:
                ref_rows.append(f"• Bank / UTR Ref: `{bank_reference}`")
            if reason:
                ref_rows.append(f"• Note: _{reason}_")
            timeline_note = (
                "The corporate refund has been completed by Cashfree."
                if is_done
                else (
                    "Refund could not settle; invoice balance has been restored."
                    if is_fail
                    else "Corporate refunds usually settle within 3–5 business days."
                )
            )
            return (
                f"🏥 *{lab_name}*\n"
                f"_Corporate Refund Update_\n"
                f"{divider}\n\n"
                f"Dear *{company_name}*,\n"
                f"Your corporate invoice refund has been *{headline}*.\n\n"
                + "\n".join(ref_rows) + "\n\n"
                f"ℹ️ _{timeline_note}_"
            )

        elif event_type == "status_update":
            status_label = self._format_sample_status_label(context.get("status", ""))
            return (
                f"🏥 *{lab_name}*\n"
                f"_Sample Tracking Update_\n"
                f"{divider}\n\n"
                f"Dear *{patient_name}*,\n"
                f"Here is an update on your lab sample:\n\n"
                f"• Patient ID: `{patient_code}`\n"
                f"• Current Stage: *{status_label}*\n\n"
                f"_We will update you again once your report is ready._"
            )
        return ""

    def send(self, event_type: str, recipient_email: str, context: Dict[str, Any]) -> bool:
        try:
            from backend.app.config import settings
            from backend.app.services.whatsapp_service import whatsapp_service

            if not settings.WHATSAPP_ENABLED:
                logger.info("WhatsApp notifications disabled in settings — skipping")
                return False

            mobile = context.get("mobile") or recipient_email
            if not mobile:
                logger.warning("No recipient mobile number provided — skipping WhatsApp notification")
                return False

            clean_mobile = "".join(filter(str.isdigit, str(mobile)))
            if not clean_mobile:
                return False

            patient_name = context.get("patient_name", "Patient")
            patient_code = context.get("patient_code", "")

            # 1. Report Ready Event — TEXT NOTIFICATION ONLY (No PDF attached)
            if event_type == "report_ready":
                text = self._build_whatsapp_message(event_type, context)
                return whatsapp_service.send_text(
                    clean_mobile,
                    text,
                    idempotency_key=f"report_ready:{patient_code}:{clean_mobile}"
                )

            # 1b. Report Released Event — DISPATCH OFFICIAL PDF DOCUMENT
            elif event_type == "report_released":
                attachment_bytes = context.get("attachment_bytes")
                attachment_name = context.get("attachment_name", f"Report_{patient_code}.pdf")
                return whatsapp_service.send_report(
                    mobile=clean_mobile,
                    patient_name=patient_name,
                    patient_code=patient_code,
                    pdf_bytes=attachment_bytes,
                    file_name=attachment_name
                )

            # 2. Patient Registration Event — SEND NAME, NUMBER, AGE, PATIENT ID, BILL & UPI TXN DETAILS
            elif event_type == "patient_registered":
                text = self._build_whatsapp_message(event_type, context)
                return whatsapp_service.send_text(
                    clean_mobile,
                    text,
                    idempotency_key=f"registered:{patient_code}:{clean_mobile}"
                )

            # 2b. Cashfree UPI Payment Receipt (due collection / verified payment receipt)
            elif event_type == "payment_receipt":
                text = self._build_whatsapp_message(event_type, context)
                txn_key = context.get("cf_payment_id") or context.get("cashfree_order_id") or "receipt"
                return whatsapp_service.send_text(
                    clean_mobile,
                    text,
                    idempotency_key=f"pay_rcpt:{patient_code}:{txn_key}:{clean_mobile}"
                )

            # 2c. Cashfree Refund Status Update
            elif event_type == "refund_update":
                text = self._build_whatsapp_message(event_type, context)
                ref_key = f"{context.get('refund_id') or context.get('cashfree_order_id')}:{context.get('refund_status') or 'PENDING'}"
                return whatsapp_service.send_text(
                    clean_mobile,
                    text,
                    idempotency_key=f"refund:{patient_code}:{ref_key}:{clean_mobile}"
                )

            # 2d. Corporate Cashfree Refund Status Update
            elif event_type == "corporate_refund_update":
                text = self._build_whatsapp_message(event_type, context)
                ref_key = f"{context.get('link_id') or context.get('refund_id')}:{context.get('refund_status') or 'PENDING'}"
                return whatsapp_service.send_text(
                    clean_mobile,
                    text,
                    idempotency_key=f"corp_refund:{ref_key}:{clean_mobile}"
                )

            # 3. Status Update Event
            elif event_type == "status_update":
                status = context.get("status", "").replace("_", " ").upper()
                text = self._build_whatsapp_message(event_type, context)
                return whatsapp_service.send_text(
                    clean_mobile,
                    text,
                    idempotency_key=f"status:{patient_code}:{status}:{clean_mobile}"
                )

            # 4. OTP Event
            elif event_type == "otp":
                otp_code = context.get("otp", "")
                return whatsapp_service.send_otp(clean_mobile, otp_code, name=patient_name)

            else:
                logger.warning(f"Unhandled WhatsApp notification event: {event_type}")
                return False

        except Exception as e:
            logger.error(f"WhatsApp notification provider error: {e}")
            return False


class SmsProvider(NotificationProvider):
    """Stub — not enabled in v1. Fill in send() method to enable."""
    def send(self, event_type: str, recipient_email: str, context: Dict[str, Any]) -> bool:
        raise NotImplementedError("SMS provider not enabled in this version")


# Provider registry — add WhatsApp/SMS here when ready to enable
PROVIDER_REGISTRY: Dict[str, list] = {
    "otp": [EmailProvider()],
    "password_reset": [EmailProvider()],
    "corporate_invoice": [EmailProvider()],
    "report_ready": [EmailProvider(), WhatsAppProvider()],
    "report_released": [EmailProvider(), WhatsAppProvider()],
    "welcome_staff": [EmailProvider()],
    "welcome_admin": [EmailProvider()],
    "admin_create": [EmailProvider()],
    "password_change": [EmailProvider()],
    "delete_verify": [EmailProvider()],
    "patient_registered": [WhatsAppProvider()],
    "payment_receipt": [WhatsAppProvider()],
    "refund_update": [EmailProvider(), WhatsAppProvider()],
    "auto_refund_admin_alert": [EmailProvider()],
    "corporate_refund_update": [WhatsAppProvider()],
    "status_update": [WhatsAppProvider()],
}


def notify(event_type: str, recipient_email: str, context: Dict[str, Any]):
    print(f"  [MAIL START] notify() called: {event_type} -> {recipient_email}")
    """
    Single call point for all notifications throughout the system.
    Never call provider.send() directly — always go through this function.
    """
    if not EMAIL_NOTIFICATIONS_ENABLED:
        print(f"  [MAIL SKIP] Notification skipped (emails disabled globally): {event_type} -> {recipient_email}")
        logger.info(f"Notification skipped (emails disabled globally): {event_type} -> {recipient_email}")
        return

    providers = PROVIDER_REGISTRY.get(event_type, [])
    for provider in providers:
        try:
            provider.send(event_type, recipient_email, context)
        except NotImplementedError:
            pass
        except Exception as e:
            logger.error(f"Notification error [{event_type}]: {e}")


# Service alias for testability & unified provider access
NotificationService = WhatsAppProvider


"""Design tokens for the Apple-inspired RegektAI email template."""

from __future__ import annotations

from pydantic import BaseModel


class EmailDesignTokens(BaseModel):
    """Centralised visual tokens (colours, typography, spacing, layout, dark mode)."""

    # Identity & subject copy tokens
    brand_name: str = "RegektAI"
    agent_pronoun: str = "I’ve"
    role_scope: str = "new"
    subject_matched_template: str = "{agent_pronoun} matched {role_scope} roles to your profile."
    subject_empty_template: str = "No {role_scope} roles matched your profile."

    # Layout & responsive breakpoints (matches Apple Jobs 711px / 280px grid)
    container_width_px: int = 711
    mobile_breakpoint_px: int = 730
    mobile_width_px: int = 280

    # Typography
    brand_font_family: str = (
        "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', "
        "'Helvetica Neue', Helvetica, Arial, sans-serif"
    )
    font_family: str = (
        "-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', "
        "'Helvetica Neue', Helvetica, Arial, sans-serif"
    )
    brand_font_size: str = "18px"
    brand_font_weight: str = "600"
    brand_letter_spacing: str = "-0.015em"
    greeting_font_size: str = "17px"
    body_font_size: str = "16px"
    body_line_height: str = "26px"
    subline_font_size: str = "14px"
    subline_line_height: str = "21px"
    footer_font_size: str = "11px"
    footer_line_height: str = "15px"
    footer_brand_font_size: str = "10px"
    footer_brand_line_height: str = "13px"

    # Spacing
    wrapper_padding_bottom: str = "28px"
    brand_padding_top: str = "28px"
    main_padding_top: str = "44px"
    main_padding_top_mobile: str = "40px"
    paragraph_margin_bottom: str = "20px"
    item_margin_bottom: str = "18px"
    subline_margin_top: str = "2px"
    footer_padding: str = "25px 15px 15px 15px"
    footer_paragraph_margin_bottom: str = "12px"
    footer_brand_margin_bottom: str = "8px"

    # Light-mode colours (Apple Jobs palette)
    bg_page: str = "rgb(255, 255, 255)"
    bg_footer: str = "rgb(242, 242, 242)"
    text_primary: str = "rgb(51, 51, 51)"
    text_muted: str = "rgb(102, 102, 102)"
    text_subtle: str = "rgb(153, 153, 153)"
    link_colour: str = "rgb(0, 112, 201)"
    link_decoration: str = "none"

    # Dark-mode colours (Apple HIG dark palette)
    dark_bg_page: str = "#1c1c1e"
    dark_bg_footer: str = "#2c2c2e"
    dark_text_primary: str = "#f5f5f7"
    dark_text_muted: str = "#a1a1a6"
    dark_text_subtle: str = "#8e8e93"
    dark_link_colour: str = "#2997ff"


DEFAULT_EMAIL_TOKENS = EmailDesignTokens()

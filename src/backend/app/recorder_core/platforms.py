# -*- coding: utf-8 -*-
"""内置多平台直播间状态探测与流地址解析调度层（表驱动）。

基于 DouyinLiveRecorder v4.0.7（MIT）的 spider / stream 模块，
读取现有公共 config.ini 中的画质、代理、Cookie 与账号配置，
统一返回结构化的 StreamProbeResult，供直控 FFmpeg 录制引擎使用。
"""
from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from app import settings
from app.recorder_core.upstream import spider, stream, utils
from app.services import ini_editor

QUALITY_MAPPING = {
    "原画": "OD",
    "蓝光": "BD",
    "超清": "UHD",
    "高清": "HD",
    "标清": "SD",
    "流畅": "LD",
}

DEFAULT_OVERSEAS_HOSTS = (
    "tiktok", "sooplive", "pandalive", "winktv", "flextv",
    "popkontv", "twitch", "liveme", "showroom", "chzzk",
    "shopee", "shp", "youtu",
)

_CLEAN_NAME_RE = re.compile(r"[\/\\\:\*\？?\"\<\>\|&#.。,， ~！·\xa0]")
_VALID_SAVE_TYPES = frozenset(("TS", "MKV", "FLV", "MP4", "MP3音频", "M4A音频", "MP3", "M4A"))

# Windows 保留设备名（不含扩展名形式），带扩展名同样视为保留名。
_WINDOWS_RESERVED_NAMES = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_MAX_NAME_LENGTH = 80


def _split_host_path(url: str) -> tuple[str, str]:
    """解析 URL 的主机名与路径（归一为小写、去掉末尾斜杠）。"""
    candidate = url if "://" in url else "https://" + url
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return "", ""
    return (parts.hostname or "").lower(), (parts.path or "").strip("/")


def _token_matches(record_url: str, token: str) -> bool:
    """按 host + 路径前缀匹配路由特征，避免域名子串误命中。

    例如 `douyu.com.evil.com` 不会命中 `douyu.com/`；无 www 的 tiktok/yy、
    https 的 xhslink 短链均可正确路由。
    """
    if not token:
        return False
    host, path = _split_host_path(record_url)
    if not host:
        return token in record_url
    t_parts = urlsplit(token if "://" in token else "//" + token)
    token_host = (t_parts.hostname or "").lower()
    token_path = (t_parts.path or "").strip("/")
    if not token_host:
        return token in record_url
    if host != token_host and not host.endswith("." + token_host):
        # 无 TLD 的片段（如 live.shopee）按主机前缀匹配，保留历史兼容。
        if "." not in token_host:
            return host.startswith(token_host)
        return False
    if token_path and path != token_path and not path.startswith(token_path + "/"):
        return False
    return True


def _route_matches(record_url: str, tokens: tuple[str, ...]) -> bool:
    return any(_token_matches(record_url, token) for token in tokens)

# 直出型平台：(匹配域名元组, 平台名, config.ini Cookie 键, spider 函数名)
_DIRECT_ROUTES: tuple[tuple[tuple[str, ...], str, str, str], ...] = (
    (("http://xhslink.com/", "https://www.xiaohongshu.com/"), "小红书直播", "小红书cookie", "get_xhs_stream_url"),
    (("www.bigo.tv/", "slink.bigovideo.tv/"), "Bigo直播", "bigo_cookie", "get_bigo_stream_url"),
    (("https://app.blued.cn/",), "Blued直播", "blued_cookie", "get_blued_stream_url"),
    (("qiandurebo.com/",), "千度热播", "千度热播_cookie", "get_qiandurebo_stream_data"),
    (("fm.missevan.com/",), "猫耳FM直播", "猫耳fm_cookie", "get_maoerfm_stream_url"),
    (("look.163.com/",), "Look直播", "look_cookie", "get_looklive_stream_url"),
    (("kugou.com/",), "酷狗直播", "kugou_cookie", "get_kugou_stream_url"),
    (("www.liveme.com/",), "LiveMe", "liveme_cookie", "get_liveme_stream_url"),
    (("www.huajiao.com/",), "花椒直播", "huajiao_cookie", "get_huajiao_stream_url"),
    (("7u66.com/",), "流星直播", "liuxing_cookie", "get_liuxing_stream_url"),
    (("live.tlclw.com/",), "畅聊直播", "changliao_cookie", "get_changliao_stream_url"),
    (("ybw1666.com/",), "音播直播", "yinbo_cookie", "get_yinbo_stream_url"),
    (("www.inke.cn/",), "映客直播", "yingke_cookie", "get_yingke_stream_url"),
    (("www.zhihu.com/",), "知乎直播", "zhihu_cookie", "get_zhihu_stream_url"),
    (("www.haixiutv.com/",), "嗨秀直播", "haixiu_cookie", "get_haixiu_stream_url"),
    (("vvxqiu.com/",), "VV星球", "vvxqiu_cookie", "get_vvxqiu_stream_url"),
    (("17.live/",), "17Live", "17live_cookie", "get_17live_stream_url"),
    (("www.lang.live/",), "浪Live", "langlive_cookie", "get_langlive_stream_url"),
    (("m.pp.weimipopo.com/",), "漂漂直播", "pplive_cookie", "get_pplive_stream_url"),
    ((".6.cn/",), "六间房直播", "6room_cookie", "get_6room_stream_url"),
    (("lehaitv.com/",), "乐嗨直播", "lehaitv_cookie", "get_haixiu_stream_url"),
    (("h.catshow168.com/",), "花猫直播", "huamao_cookie", "get_pplive_stream_url"),
    (("live.shopee", "shp.ee/"), "shopee", "shopee_cookie", "get_shopee_stream_url"),
    (("3.cn", "m.jd.com"), "京东直播", "jd_cookie", "get_jd_stream_url"),
    (("www.miguvideo.com", "m.miguvideo.com"), "咪咕直播", "migu_cookie", "get_migu_stream_url"),
    (("show.lailianjie.com",), "连接直播", "lianjie_cookie", "get_lianjie_stream_url"),
    (("www.imkktv.com",), "来秀直播", "laixiu_cookie", "get_laixiu_stream_url"),
    (("www.picarto.tv",), "Picarto", "picarto_cookie", "get_picarto_stream_url"),
)

# 标准两段型平台：(匹配域名元组, 平台名, Cookie 键, spider 函数名, stream.get_stream_url 额外参数)
_STANDARD_STREAM_ROUTES: tuple[tuple[tuple[str, ...], str, str, str, dict[str, Any]], ...] = (
    (("www.pandalive.co.kr/",), "PandaTV", "pandatv_cookie", "get_pandatv_stream_data", {"spec": True}),
    (("www.winktv.co.kr/",), "WinkTV", "winktv_cookie", "get_winktv_stream_data", {"spec": True}),
    (("live.baidu.com/",), "百度直播", "baidu_cookie", "get_baidu_stream_data", {}),
    (("weibo.com/",), "微博直播", "weibo_cookie", "get_weibo_stream_data", {"hls_extra_key": "m3u8_url"}),
    (("twitch.tv/",), "TwitchTV", "twitch_cookie", "get_twitchtv_stream_data", {"spec": True}),
    (("showroom-live.com/",), "ShowRoom", "showroom_cookie", "get_showroom_stream_data", {"spec": True}),
    (("live.acfun.cn/", "m.acfun.cn/"), "Acfun", "acfun_cookie", "get_acfun_stream_data", {"url_type": "flv", "flv_extra_key": "url"}),
    (("chzzk.naver.com/",), "CHZZK", "chzzk_cookie", "get_chzzk_stream_data", {"spec": True}),
    (("www.youtube.com/", "youtu.be/"), "Youtube", "youtube_cookie", "get_youtube_stream_url", {"spec": True}),
    (("tb.cn",), "淘宝直播", "taobao_cookie", "get_taobao_stream_url", {"url_type": "all", "hls_extra_key": "hlsUrl", "flv_extra_key": "flvUrl"}),
    (("faceit.com/",), "faceit", "faceit_cookie", "get_faceit_stream_data", {"spec": True}),
)


@dataclass(frozen=True)
class RecorderSettings:
    """从 config.ini 解析的录制器运行参数快照。"""
    video_save_type: str = "TS"
    default_quality: str = "原画"
    use_proxy: bool = False
    proxy_addr: str = ""
    proxy_platforms: tuple[str, ...] = DEFAULT_OVERSEAS_HOSTS
    extra_proxy_platforms: tuple[str, ...] = ()
    max_request: int = 3
    delay_seconds: int = 300
    split_video_by_time: bool = True
    split_time: int = 1800
    enable_https_recording: bool = False
    clean_emoji: bool = True
    filename_by_title: bool = False
    cookies: dict[str, str] = field(default_factory=dict)
    accounts: dict[str, str] = field(default_factory=dict)
    auth: dict[str, str] = field(default_factory=dict)


@dataclass
class StreamProbeResult:
    """单次直播间探测的结构化结果。"""
    platform: str
    url: str
    anchor_name: str = ""
    title: str = ""
    is_live: bool = False
    record_url: str | None = None
    flv_url: str | None = None
    m3u8_url: str | None = None
    headers: str | None = None
    proxy_addr: str | None = None
    only_flv: bool = False
    only_audio: bool = False
    error: str | None = None


def _as_bool(raw: Any, default: bool = False) -> bool:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in ("是", "true", "1", "yes", "on"):
        return True
    if text in ("否", "false", "0", "no", "off"):
        return False
    return default


def _as_int(raw: Any, default: int, minimum: int = 1) -> int:
    try:
        return max(minimum, int(float(str(raw).strip())))
    except (TypeError, ValueError):
        return default


def _split_csv(raw: Any) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in str(raw).replace("，", ",").split(",") if item.strip())


def load_recorder_settings() -> RecorderSettings:
    """读取当前 config.ini 中的录制参数、代理与各平台 Cookie。"""
    try:
        values = ini_editor.get_values(ini_editor.load_file(settings.CONFIG_INI))
    except (OSError, ValueError):
        return RecorderSettings()

    rec = values.get("录制设置", {})
    save_type = str(rec.get("视频保存格式ts|mkv|flv|mp4|mp3音频|m4a音频", "TS") or "TS").strip().upper()
    if save_type not in _VALID_SAVE_TYPES:
        save_type = "TS"

    quality = str(rec.get("原画|超清|高清|标清|流畅", "原画") or "原画").strip()
    if quality not in QUALITY_MAPPING:
        quality = "原画"

    return RecorderSettings(
        video_save_type=save_type,
        default_quality=quality,
        use_proxy=_as_bool(rec.get("是否使用代理ip(是/否)"), False),
        proxy_addr=str(rec.get("代理地址", "") or "").strip(),
        proxy_platforms=_split_csv(rec.get("使用代理录制的平台(逗号分隔)")) or DEFAULT_OVERSEAS_HOSTS,
        extra_proxy_platforms=_split_csv(rec.get("额外使用代理录制的平台(逗号分隔)")),
        max_request=_as_int(rec.get("同一时间访问网络的线程数"), 3, minimum=1),
        delay_seconds=_as_int(rec.get("循环时间(秒)"), 300, minimum=5),
        split_video_by_time=_as_bool(rec.get("分段录制是否开启"), True),
        split_time=_as_int(rec.get("视频分段时间(秒)"), 1800, minimum=60),
        enable_https_recording=_as_bool(rec.get("是否强制启用https录制"), False),
        clean_emoji=_as_bool(rec.get("是否去除名称中的表情符号"), True),
        filename_by_title=_as_bool(rec.get("保存文件名是否包含标题"), False),
        cookies={k.strip(): str(v).strip() for k, v in values.get("Cookie", {}).items()},
        accounts={k.strip(): str(v).strip() for k, v in values.get("账号密码", {}).items()},
        auth={k.strip(): str(v).strip() for k, v in values.get("Authorization", {}).items()},
    )


def safe_path_component(text: str) -> str:
    """净化文件系统路径组件：去掉 `%`、控制字符、保留设备名、尾点并限长。"""
    raw = (text or "").strip()
    cleaned = _CLEAN_NAME_RE.sub("_", raw)
    cleaned = cleaned.replace("（", "(").replace("）", ")")
    cleaned = cleaned.replace("%", "")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)
    cleaned = cleaned.rstrip(". ").strip("_")
    cleaned = cleaned[:_MAX_NAME_LENGTH].rstrip(". ")
    if (raw.partition(".")[0].rstrip().upper() in _WINDOWS_RESERVED_NAMES
            or cleaned.upper() in _WINDOWS_RESERVED_NAMES):
        cleaned = ("_" + cleaned)[:_MAX_NAME_LENGTH].rstrip(". ")
    return cleaned or "空白昵称"


def clean_anchor_name(text: str, *, strip_emoji: bool = True) -> str:
    """清理主播名或标题中的文件系统非法字符。"""
    if strip_emoji:
        text = utils.remove_emojis(text or "", "_")
    return safe_path_component(text)


def quality_code(quality_zh: str | None, fallback: str = "原画") -> str:
    name = (quality_zh or "").strip() or fallback
    return QUALITY_MAPPING.get(name, QUALITY_MAPPING.get(fallback, "OD"))


def resolve_proxy(url: str, cfg: RecorderSettings) -> str | None:
    """按 config.ini 代理开关与平台名单计算当前链接使用的代理地址。"""
    if not cfg.use_proxy or not cfg.proxy_addr:
        return None
    for host in (*cfg.proxy_platforms, *cfg.extra_proxy_platforms):
        if host and host in url:
            return cfg.proxy_addr
    return None


def record_headers(platform: str, live_url: str) -> str | None:
    """部分平台拉流所需的 Referer / Origin HTTP 请求头。"""
    live_domain = "/".join(live_url.split("/")[0:3])
    return {
        "PandaTV": "origin:https://www.pandalive.co.kr",
        "WinkTV": "origin:https://www.winktv.co.kr",
        "PopkonTV": "origin:https://www.popkontv.com",
        "FlexTV": "origin:https://www.flextv.co.kr",
        "千度热播": "referer:https://qiandurebo.com",
        "17Live": "referer:https://17.live/en/live/6302408",
        "浪Live": "referer:https://www.lang.live",
        "shopee": f"origin:{live_domain}",
        "Blued直播": "referer:https://app.blued.cn",
    }.get(platform)


def select_source_url(link: str, port_info: dict[str, Any]) -> str | None:
    """抖音与 TikTok 优先选用非 H.265 的 FLV 源，否则回退 HLS/record_url。"""
    if any(token in link for token in ("douyin", "tiktok")):
        flv_url = port_info.get("flv_url")
        if flv_url:
            codec = utils.get_query_params(flv_url, "codec")
            if not (codec and codec[0] == "h265"):
                return flv_url
    return port_info.get("record_url") or port_info.get("m3u8_url") or port_info.get("flv_url")


# ---------- 专用解析器（含账号密码、特殊流解析函数或双模式） ----------
async def _probe_douyin(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    cookie = cfg.cookies.get("抖音cookie", "")
    fn = spider.get_douyin_web_stream_data if ("v.douyin.com" not in url and "/user/" not in url) else spider.get_douyin_app_stream_data
    return await stream.get_douyin_stream_url(await fn(url=url, proxy_addr=proxy, cookies=cookie), quality, proxy)


async def _probe_tiktok(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    data = await spider.get_tiktok_stream_data(url=url, proxy_addr=proxy, cookies=cfg.cookies.get("tiktok_cookie", ""))
    return await stream.get_tiktok_stream_url(data, quality, proxy)


async def _probe_kuaishou(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    data = await spider.get_kuaishou_stream_data(url=url, proxy_addr=proxy, cookies=cfg.cookies.get("快手cookie", ""))
    return await stream.get_kuaishou_stream_url(data, quality)


async def _probe_huya(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    cookie = cfg.cookies.get("虎牙cookie", "")
    normalized = url.strip().rstrip("/")
    if "://m.huya.com/" in normalized:
        normalized = normalized.replace("://m.huya.com/", "://www.huya.com/", 1)
    if quality not in ("OD", "BD", "UHD"):
        data = await spider.get_huya_stream_data(url=normalized, proxy_addr=proxy, cookies=cookie)
        return await stream.get_huya_stream_url(data, quality)
    return await spider.get_huya_app_stream_url(url=normalized, proxy_addr=proxy, cookies=cookie)


async def _probe_douyu(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    cookie = cfg.cookies.get("斗鱼cookie", "")
    normalized = url.strip().rstrip("/")
    data = await spider.get_douyu_info_data(url=normalized, proxy_addr=proxy, cookies=cookie)
    return await stream.get_douyu_stream_url(data, video_quality=quality, cookies=cookie, proxy_addr=proxy)


async def _probe_yy(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    data = await spider.get_yy_stream_data(url=url, proxy_addr=proxy, cookies=cfg.cookies.get("yy_cookie", ""))
    return await stream.get_yy_stream_url(data)


async def _probe_bilibili(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    cookie = cfg.cookies.get("b站cookie", "")
    normalized = url.strip().rstrip("/")
    data = await spider.get_bilibili_room_info(url=normalized, proxy_addr=proxy, cookies=cookie)
    return await stream.get_bilibili_stream_url(data, video_quality=quality, cookies=cookie, proxy_addr=proxy)


async def _probe_soop(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    data = await spider.get_sooplive_stream_data(
        url=url, proxy_addr=proxy, cookies=cfg.cookies.get("sooplive_cookie", ""),
        username=cfg.accounts.get("sooplive账号", ""), password=cfg.accounts.get("sooplive密码", ""),
    )
    return await stream.get_stream_url(data, quality, spec=True)


async def _probe_netease(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    data = await spider.get_netease_stream_data(url=url, cookies=cfg.cookies.get("netease_cookie", ""))
    return await stream.get_netease_stream_url(data, quality)


async def _probe_flextv(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    data = await spider.get_flextv_stream_data(
        url=url, proxy_addr=proxy, cookies=cfg.cookies.get("flextv_cookie", ""),
        username=cfg.accounts.get("flextv账号", ""), password=cfg.accounts.get("flextv密码", ""),
    )
    if isinstance(data, dict) and "play_url_list" in data:
        return await stream.get_stream_url(data, quality, spec=True)
    return data


async def _probe_popkontv(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    return await spider.get_popkontv_stream_url(
        url=url, proxy_addr=proxy, access_token=cfg.auth.get("popkontv_token", ""),
        username=cfg.accounts.get("popkontv账号", ""), password=cfg.accounts.get("popkontv密码", ""),
        partner_code=cfg.accounts.get("partner_code", "P-00001"),
    )


async def _probe_twitcasting(url: str, quality: str, proxy: str | None, cfg: RecorderSettings):
    data = await spider.get_twitcasting_stream_url(
        url=url, proxy_addr=proxy, cookies=cfg.cookies.get("twitcasting_cookie", ""),
        account_type=cfg.accounts.get("twitcasting账号类型", "normal"),
        username=cfg.accounts.get("twitcasting账号", ""), password=cfg.accounts.get("twitcasting密码", ""),
    )
    return await stream.get_stream_url(data, quality, spec=False)


_CustomHandler = Callable[[str, str, str | None, RecorderSettings], Awaitable[dict[str, Any] | None]]
_CUSTOM_ROUTES: tuple[tuple[tuple[str, ...], str, _CustomHandler], ...] = (
    (("douyin.com/",), "抖音直播", _probe_douyin),
    (("tiktok.com", "www.tiktok.com"), "TikTok直播", _probe_tiktok),
    (("https://live.kuaishou.com/",), "快手直播", _probe_kuaishou),
    (("huya.com/",), "虎牙直播", _probe_huya),
    (("douyu.com/",), "斗鱼直播", _probe_douyu),
    (("yy.com", "www.yy.com"), "YY直播", _probe_yy),
    (("live.bilibili.com/",), "B站直播", _probe_bilibili),
    (("sooplive.co.kr/", "sooplive.com/"), "SOOP", _probe_soop),
    (("cc.163.com/",), "网易CC直播", _probe_netease),
    (("www.flextv.co.kr/", "www.ttinglive.com/"), "FlexTV", _probe_flextv),
    (("www.popkontv.com/",), "PopkonTV", _probe_popkontv),
    (("twitcasting.tv/",), "TwitCasting", _probe_twitcasting),
)

# 自动汇总所有已注册平台的域名特征（单一事实来源）
_SUPPORTED_TOKENS: tuple[str, ...] = tuple(
    token
    for group in (
        *(tokens for tokens, _, _ in _CUSTOM_ROUTES),
        *(tokens for tokens, _, _, _ in _DIRECT_ROUTES),
        *(tokens for tokens, _, _, _, _ in _STANDARD_STREAM_ROUTES),
    )
    for token in group
)


async def _probe_async(
    record_url: str,
    record_quality: str,
    proxy_address: str | None,
    cfg: RecorderSettings,
) -> tuple[str, dict[str, Any] | None]:
    """按声明式路由表匹配平台并异步调用 DouyinLiveRecorder 解析器。"""
    for tokens, name, handler in _CUSTOM_ROUTES:
        if _route_matches(record_url, tokens):
            return name, await handler(record_url, record_quality, proxy_address, cfg)

    for tokens, name, cookie_key, spider_fn in _DIRECT_ROUTES:
        if _route_matches(record_url, tokens):
            fn = getattr(spider, spider_fn)
            return name, await fn(record_url, proxy_addr=proxy_address, cookies=cfg.cookies.get(cookie_key, ""))

    for tokens, name, cookie_key, spider_fn, extra in _STANDARD_STREAM_ROUTES:
        if _route_matches(record_url, tokens):
            fn = getattr(spider, spider_fn)
            data = await fn(url=record_url, proxy_addr=proxy_address, cookies=cfg.cookies.get(cookie_key, ""))
            return name, await stream.get_stream_url(data, record_quality, **extra)

    if ".m3u8" in record_url or ".flv" in record_url:
        info: dict[str, Any] = {
            "anchor_name": "自定义录制直播_" + str(uuid.uuid4())[:8],
            "is_live": True,
            "record_url": record_url,
            ("flv_url" if ".flv" in record_url else "m3u8_url"): record_url,
        }
        return "自定义录制直播", info

    return "未知平台", None


def probe_stream(
    record_url: str,
    quality_zh: str | None = None,
    cfg: RecorderSettings | None = None,
) -> StreamProbeResult:
    """同步探测单个直播间的开播状态与可用流地址。"""
    active_cfg = cfg or load_recorder_settings()
    code = quality_code(quality_zh, active_cfg.default_quality)

    # 用 urlsplit 清理路径末尾斜杠并重组 URL，保留原始 scheme/query。
    try:
        _u = record_url.strip()
        _parts = urlsplit(_u if "://" in _u else "https://" + _u)
        record_url = _parts._replace(path=_parts.path.rstrip("/")).geturl()
    except ValueError:
        pass
    proxy_address = resolve_proxy(record_url, active_cfg)

    if ".m3u8" in record_url or ".flv" in record_url:
        is_flv = ".flv" in record_url
        return StreamProbeResult(
            platform="自定义录制直播",
            url=record_url,
            anchor_name="自定义录制直播_" + str(uuid.uuid4())[:8],
            is_live=True,
            record_url=record_url,
            flv_url=record_url if is_flv else None,
            m3u8_url=None if is_flv else record_url,
            proxy_addr=proxy_address,
        )

    if not any(_token_matches(record_url, token) for token in _SUPPORTED_TOKENS):
        return StreamProbeResult(platform="未知平台", url=record_url, error="不支持的直播间地址")

    try:
        platform, port_info = asyncio.run(_probe_async(record_url, code, proxy_address, active_cfg))
    except Exception as exc:
        return StreamProbeResult(
            platform="未知平台",
            url=record_url,
            proxy_addr=proxy_address,
            error=f"{type(exc).__name__}: {exc}",
        )

    if platform == "未知平台":
        return StreamProbeResult(platform=platform, url=record_url, error="不支持的直播间地址")

    if not isinstance(port_info, dict) or not port_info.get("anchor_name"):
        return StreamProbeResult(
            platform=platform,
            url=record_url,
            proxy_addr=proxy_address,
            error="网址内容获取失败",
        )

    anchor = clean_anchor_name(str(port_info.get("anchor_name", "")), strip_emoji=active_cfg.clean_emoji)
    title = clean_anchor_name(str(port_info.get("title", "")), strip_emoji=active_cfg.clean_emoji) if port_info.get("title") else ""
    is_live = bool(port_info.get("is_live"))
    real_url = select_source_url(record_url, port_info) if is_live else None

    if real_url and platform != "自定义录制直播":
        if active_cfg.enable_https_recording and real_url.startswith("http://"):
            real_url = real_url.replace("http://", "https://", 1)
        if platform in ("shopee", "咪咕直播"):
            real_url = real_url.replace("https://", "http://", 1)

    return StreamProbeResult(
        platform=platform,
        url=record_url,
        anchor_name=anchor,
        title=title,
        is_live=is_live,
        record_url=real_url,
        flv_url=port_info.get("flv_url"),
        m3u8_url=port_info.get("m3u8_url"),
        headers=record_headers(platform, record_url),
        proxy_addr=proxy_address,
        only_flv=platform in ("shopee", "花椒直播"),
        only_audio=platform in ("猫耳FM直播",),
    )

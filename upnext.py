#!/usr/bin/env python3
"""
UpNext — macOS menu bar app, dot-style popover.
NSStatusItem + NSPopover + WKWebView. Reads macOS Calendar via EventKit.
"""

import os, re, datetime, calendar, json
import objc
import AppKit
import WebKit
import EventKit
import Foundation

MEET_RE  = re.compile(r'https://meet\.google\.com/[a-z0-9\-]+', re.IGNORECASE)
ZOOM_RE  = re.compile(r'https://[a-z0-9.]*zoom\.us/j/[^\s<>"\']+', re.IGNORECASE)
TEAMS_RE = re.compile(r'https://teams\.microsoft\.com/l/meetup-join/[^\s<>"\']+', re.IGNORECASE)

def extract_join_link(text):
    if not text: return None
    m = MEET_RE.search(text)
    if m: return m.group(0)
    m = ZOOM_RE.search(text)
    if m: return m.group(0).rstrip(')')
    m = TEAMS_RE.search(text)
    if m: return m.group(0).rstrip(')')
    return None

# ── NSDate helpers ─────────────────────────────────────────────────────────────

_NS_EPOCH_UNIX = 978307200

def from_ns(ns):
    return datetime.datetime.fromtimestamp(
        ns.timeIntervalSinceReferenceDate() + _NS_EPOCH_UNIX)

def to_ns(dt):
    return Foundation.NSDate.dateWithTimeIntervalSinceReferenceDate_(
        dt.timestamp() - _NS_EPOCH_UNIX)

# ── EventKit ───────────────────────────────────────────────────────────────────

HIDDEN_CALS_KEY = "UpNextHiddenCalendars"

def load_hidden_cals():
    v = Foundation.NSUserDefaults.standardUserDefaults().arrayForKey_(HIDDEN_CALS_KEY)
    return set(str(x) for x in (v or []))

def toggle_calendar(cal_id):
    hidden = load_hidden_cals()
    hidden.symmetric_difference_update({cal_id})
    Foundation.NSUserDefaults.standardUserDefaults().setObject_forKey_(sorted(hidden), HIDDEN_CALS_KEY)

def visible_calendars(store):
    hidden = load_hidden_cals()
    return [c for c in (store.calendarsForEntityType_(EventKit.EKEntityTypeEvent) or [])
            if str(c.calendarIdentifier()) not in hidden]

def calendar_choices(store):
    """(id, title, css colour, source title) for every event calendar, grouped by source."""
    out = []
    for c in (store.calendarsForEntityType_(EventKit.EKEntityTypeEvent) or []):
        col = c.color(); css = "#888"
        if col:
            css = "rgb(%d,%d,%d)" % (int(col.redComponent()*255), int(col.greenComponent()*255), int(col.blueComponent()*255))
        src = c.source().title() if c.source() else ""
        out.append((str(c.calendarIdentifier()), str(c.title()), css, str(src)))
    out.sort(key=lambda x: (x[3].lower(), x[1].lower()))
    return out

def _fetch_single_month(store, year, month):
    last_day = calendar.monthrange(year, month)[1]
    sod = datetime.datetime(year, month, 1, 0, 0, 0)
    eod = datetime.datetime(year, month, last_day, 23, 59, 59)
    cals = visible_calendars(store)
    pred = store.predicateForEventsWithStartDate_endDate_calendars_(
        to_ns(sod), to_ns(eod), cals)
    raw = store.eventsMatchingPredicate_(pred) or []
    events = []
    show_allday = load_show_allday()
    for ev in raw:
        if ev.isAllDay() and not show_allday: continue
        title    = ev.title() or "Untitled"
        start    = from_ns(ev.startDate())
        end      = from_ns(ev.endDate())
        notes    = ev.notes()    or ""
        location = ev.location() or ""
        url_prop = ev.URL()
        url_str  = str(url_prop) if url_prop else ""
        cal_obj  = ev.calendar()
        color    = "#007AFF"
        if cal_obj:
            c = cal_obj.color()
            if c:
                r = int(c.redComponent()   * 255)
                g = int(c.greenComponent() * 255)
                b = int(c.blueComponent()  * 255)
                color = f"rgb({r},{g},{b})"
        join_link = extract_join_link(notes + " " + location + " " + url_str)
        # participation: 0=unknown,1=pending,2=accepted,3=declined,4=tentative
        accepted   = True
        declined   = False
        has_others = False
        attendees  = ev.attendees()
        if attendees:
            for a in attendees:
                if a.isCurrentUser():
                    status   = a.participantStatus()
                    declined = (status == 3)
                    accepted = (status == 2)
                else:
                    has_others = True
        if declined: continue
        events.append({
            "date":       start.strftime("%Y-%m-%d"),
            "title":      title,
            "start":      start.strftime("%-I:%M %p"),
            "end":        end.strftime("%-I:%M %p"),
            "start_dt":   start.isoformat(),
            "end_dt":     end.isoformat(),
            "color":      color,
            "join_link":  join_link or "",
            "accepted":   accepted,
            "has_others": has_others,
            "all_day":    bool(ev.isAllDay()),
        })
    return events

REMINDER_GREEN = "rgb(46,107,62)"   # the phone gives every reminder this forest green

def fetch_reminders(store, y0, m0, y1, m1):
    """Incomplete Apple Reminders with a due date between the start of (y0, m0) and the end of (y1, m1)."""
    try:
        if int(EventKit.EKEventStore.authorizationStatusForEntityType_(EventKit.EKEntityTypeReminder)) != 3:
            return []
    except Exception:
        return []
    import threading
    last = calendar.monthrange(y1, m1)[1]
    start = Foundation.NSDate.dateWithTimeIntervalSince1970_(datetime.datetime(y0, m0, 1).timestamp())
    end   = Foundation.NSDate.dateWithTimeIntervalSince1970_(datetime.datetime(y1, m1, last, 23, 59, 59).timestamp())
    pred  = store.predicateForIncompleteRemindersWithDueDateStarting_ending_calendars_(start, end, None)
    out, done = [], threading.Event()
    def cb(reminders):
        try:
            for r in (reminders or []):
                dc = r.dueDateComponents()
                if dc is None or dc.year() == Foundation.NSDateComponentUndefined:
                    continue
                has_time = dc.hour() != Foundation.NSDateComponentUndefined
                hh = int(dc.hour()) if has_time else 0
                mm = int(dc.minute()) if has_time and dc.minute() != Foundation.NSDateComponentUndefined else 0
                due = datetime.datetime(int(dc.year()), int(dc.month()), int(dc.day()), hh, mm)
                out.append({
                    "date": due.strftime("%Y-%m-%d"), "title": str(r.title() or "Reminder"),
                    "start": due.strftime("%-I:%M %p") if has_time else "", "end": "",
                    "start_dt": due.isoformat(), "end_dt": due.isoformat(),
                    "color": REMINDER_GREEN, "join_link": "", "accepted": True, "has_others": False,
                    "all_day": not has_time, "reminder": True,
                })
        finally:
            done.set()
    store.fetchRemindersMatchingPredicate_completion_(pred, cb)
    done.wait(3.0)
    return out

def fetch_month_events(store):
    """Fetch prev, current, and next month events for navigation."""
    try:
        store.reset()                          # drop cached objects so deleted or edited events are re-read
        store.refreshSourcesIfNecessary()
    except Exception:
        pass
    now  = datetime.datetime.now()
    y, m = now.year, now.month
    months = []
    # prev month
    pm, py = (m - 1, y) if m > 1 else (12, y - 1)
    months.append((py, pm))
    months.append((y, m))
    # next month
    nm, ny = (m + 1, y) if m < 12 else (1, y + 1)
    months.append((ny, nm))

    seen = set()
    all_events = []
    for yr, mo in months:
        for ev in _fetch_single_month(store, yr, mo):
            key = (ev["start_dt"], ev["title"])
            if key not in seen:
                seen.add(key)
                all_events.append(ev)
    if load_show_reminders():
        all_events.extend(fetch_reminders(store, months[0][0], months[0][1], months[2][0], months[2][1]))
    all_events.sort(key=lambda e: e["start_dt"])
    return all_events

def fetch_year_counts(store):
    year  = datetime.date.today().year
    start = datetime.datetime(year, 1, 1)
    end   = datetime.datetime(year, 12, 31, 23, 59, 59)
    ns_start = Foundation.NSDate.dateWithTimeIntervalSince1970_(start.timestamp())
    ns_end   = Foundation.NSDate.dateWithTimeIntervalSince1970_(end.timestamp())
    pred   = store.predicateForEventsWithStartDate_endDate_calendars_(ns_start, ns_end, visible_calendars(store))
    events = store.eventsMatchingPredicate_(pred) or []
    counts = {}
    for ev in events:
        if ev.isAllDay():
            continue
        attendees = ev.attendees()
        if attendees:
            declined = False
            for a in attendees:
                if a.isCurrentUser() and a.participantStatus() == 3:
                    declined = True
                    break
            if declined:
                continue
        ts = ev.startDate().timeIntervalSince1970()
        d  = datetime.datetime.fromtimestamp(ts).date().isoformat()
        counts[d] = counts.get(d, 0) + 1
    return counts

def build_year_html(counts, year, dark):
    counts_json = __import__('json').dumps(counts)
    bg_css  = "#000000" if dark else "#E9E8DA"
    txt_css = "#F1ECE6" if dark else "#1F2A22"
    sub_css = "#A89E95" if dark else "#4F5E52"
    return f"""<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
  * {{ margin:0; padding:0; box-sizing:border-box; }}
  html, body {{
    width: 100%; height: 100%;
    overflow: hidden;
    background: {bg_css};
    font-family: 'Menlo', 'SF Mono', monospace;
    color: {txt_css};
    border-radius: 14px;
  }}
  body {{
    padding: 18px 20px 14px;
    user-select: none; -webkit-user-select: none;
  }}
  #title {{ font-size:13px; font-weight:600; margin-bottom:12px; letter-spacing:0.4px; }}
  #grid  {{ display:flex; gap:4px; align-items:flex-start; }}
  .mc    {{ display:flex; flex-direction:column; align-items:flex-start; gap:2px; }}
  .ml    {{ font-size:10px; color:{sub_css}; margin-bottom:4px; letter-spacing:0.3px; }}
  .mw    {{ display:flex; gap:2px; }}
  .wc    {{ display:flex; flex-direction:column; gap:2px; }}
  .day   {{ width:12px; height:12px; border-radius:2px; background:{'#1e3320' if dark else '#dce8dc'}; }}
  .day.l1 {{ background:{'#1f5c27' if dark else '#a8d5a2'}; }}
  .day.l2 {{ background:{'#2d8c3a' if dark else '#6abf69'}; }}
  .day.l3 {{ background:{'#3ab84c' if dark else '#34a853'}; }}
  .day.l4 {{ background:{'#4ddd62' if dark else '#1e7e34'}; }}
  .day.today {{ outline:1.5px solid {'#aaffaa' if dark else '#1a6e2e'}; outline-offset:1px; }}
  .day.empty {{ background:transparent; }}
  #legend {{ display:flex; align-items:center; gap:6px; margin-top:12px; font-size:10px; color:{sub_css}; }}
  #legend .day {{ width:10px; height:10px; }}
</style></head><body>
<div id="title"></div>
<div id="grid"></div>
<div id="legend">
  Less
  <div class="day"></div>
  <div class="day l1"></div>
  <div class="day l2"></div>
  <div class="day l3"></div>
  <div class="day l4"></div>
  More
</div>
<script>
var counts={counts_json}, year={year};
var today=new Date().toISOString().slice(0,10);
function lvl(n){{ return !n?'':n<=1?'l1':n<=3?'l2':n<=6?'l3':'l4'; }}
function p(n){{ return n<10?'0'+n:''+n; }}
var total=Object.values(counts).reduce(function(a,b){{return a+b;}},0);
document.getElementById('title').textContent=year+': '+total+' meetings';
var grid=document.getElementById('grid');
var MONTHS=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
for(var m=0;m<12;m++){{
  var col=document.createElement('div'); col.className='mc';
  var lbl=document.createElement('div'); lbl.className='ml'; lbl.textContent=MONTHS[m]; col.appendChild(lbl);
  var mw=document.createElement('div'); mw.className='mw';
  var days=new Date(year,m+1,0).getDate(), fdow=new Date(year,m,1).getDay();
  var weeks=[],wk=[];
  for(var p2=0;p2<fdow;p2++) wk.push(null);
  for(var d=1;d<=days;d++){{ wk.push(d); if(wk.length===7){{weeks.push(wk);wk=[];}} }}
  if(wk.length) weeks.push(wk);
  weeks.forEach(function(w){{
    var wc=document.createElement('div'); wc.className='wc';
    w.forEach(function(day){{
      var c=document.createElement('div');
      if(day===null){{ c.className='day empty'; }}
      else{{
        var iso=year+'-'+p(m+1)+'-'+p(day);
        var n=counts[iso]||0, l=lvl(n);
        c.className='day'+(l?' '+l:'')+(iso===today?' today':'');
        if(n) c.title=iso+': '+n+' meeting'+(n>1?'s':'');
      }}
      wc.appendChild(c);
    }});
    mw.appendChild(wc);
  }});
  col.appendChild(mw); grid.appendChild(col);
}}
</script></body></html>"""

def event_status_str(ev_dict, now):
    start = datetime.datetime.fromisoformat(ev_dict["start_dt"])
    end   = datetime.datetime.fromisoformat(ev_dict["end_dt"])
    if end   < now:                              return "past"
    if start <= now:                             return "now"
    if (start - now).total_seconds() <= 900:    return "soon"
    return "later"

# ── menu bar icon ──────────────────────────────────────────────────────────────

def make_menubar_icon(day):
    W, H = 16.0, 16.0
    img  = AppKit.NSImage.alloc().initWithSize_(Foundation.NSMakeSize(W, H))
    img.lockFocus()
    black = AppKit.NSColor.blackColor()
    black.set()

    body = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        Foundation.NSMakeRect(0.5, 0.5, W - 1, H - 1), 2.5, 2.5)
    body.setLineWidth_(1.0)
    body.stroke()

    header_h = 4.5
    header = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        Foundation.NSMakeRect(0.5, H - header_h - 0.5, W - 1, header_h), 2.5, 2.5)
    sq = AppKit.NSBezierPath.bezierPathWithRect_(
        Foundation.NSMakeRect(0.5, H - header_h - 0.5, W - 1, header_h / 2))
    header.appendBezierPath_(sq)
    header.fill()

    for rx in (3.5, W - 3.5):
        ring = Foundation.NSMakeRect(rx - 0.8, H - header_h - 1.0, 1.6, 2.5)
        AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            ring, 0.8, 0.8).fill()

    label = str(day)
    font_size = 8.5 if len(label) == 1 else 7.5
    font  = AppKit.NSFont.systemFontOfSize_weight_(font_size, AppKit.NSFontWeightMedium)
    attrs = {
        AppKit.NSFontAttributeName:            font,
        AppKit.NSForegroundColorAttributeName: black,
    }
    ns_label = Foundation.NSString.stringWithString_(label)
    size     = ns_label.sizeWithAttributes_(attrs)
    body_top = 0.5
    body_h   = H - header_h - 1.5
    x = (W - size.width)  / 2
    y = body_top + (body_h - size.height) / 2 + 0.5
    ns_label.drawAtPoint_withAttributes_(Foundation.NSMakePoint(x, y), attrs)

    img.unlockFocus()
    img.setTemplate_(True)
    return img

# ── appearance ─────────────────────────────────────────────────────────────────

APPEARANCE_KEY = "UpNextAppearanceBlack"
REMINDERS_KEY   = "UpNextShowReminders"
ALLDAY_KEY      = "UpNextShowAllDay"
PILL_FONT_KEY   = "UpNextPillFont"
PILL_STYLE_KEY  = "UpNextPillStyle"

def load_show_countdown():
    v = Foundation.NSUserDefaults.standardUserDefaults().objectForKey_(COUNTDOWN_KEY)
    return True if v is None else bool(v)

def save_show_countdown(val):
    Foundation.NSUserDefaults.standardUserDefaults().setBool_forKey_(val, COUNTDOWN_KEY)

HAPTICS_KEY = "UpNextHaptics"
LOGIN_ASKED_KEY = "UpNextLoginAsked"

def load_haptics():
    v = Foundation.NSUserDefaults.standardUserDefaults().objectForKey_(HAPTICS_KEY)
    return True if v is None else bool(v)

def save_haptics(val):
    Foundation.NSUserDefaults.standardUserDefaults().setBool_forKey_(val, HAPTICS_KEY)

def _sm():
    try:
        objc.loadBundle("ServiceManagement", globals(), bundle_path="/System/Library/Frameworks/ServiceManagement.framework")
        return objc.lookUpClass("SMAppService").mainAppService()
    except Exception:
        return None

def login_enabled():
    sm = _sm()
    return bool(sm is not None and int(sm.status()) == 1)

def set_login(on):
    sm = _sm()
    if sm is None:
        return False
    try:
        if on:
            ok, err = sm.registerAndReturnError_(None)
        else:
            ok, err = sm.unregisterAndReturnError_(None)
        return bool(ok)
    except Exception:
        return False

def tap_haptic():
    if not load_haptics():
        return
    try:
        AppKit.NSHapticFeedbackManager.defaultPerformer().performFeedbackPattern_performanceTime_(
            AppKit.NSHapticFeedbackPatternAlignment, AppKit.NSHapticFeedbackPerformanceTimeNow)
    except Exception:
        pass

def load_show_reminders():
    v = Foundation.NSUserDefaults.standardUserDefaults().objectForKey_(REMINDERS_KEY)
    return True if v is None else bool(v)

def save_show_reminders(val):
    Foundation.NSUserDefaults.standardUserDefaults().setBool_forKey_(val, REMINDERS_KEY)

def load_show_allday():
    v = Foundation.NSUserDefaults.standardUserDefaults().objectForKey_(ALLDAY_KEY)
    return bool(v) if v is not None else False

def save_show_allday(val):
    Foundation.NSUserDefaults.standardUserDefaults().setBool_forKey_(val, ALLDAY_KEY)

def load_pill_font():
    v = Foundation.NSUserDefaults.standardUserDefaults().stringForKey_(PILL_FONT_KEY)
    return v if v in ("rounded", "mono") else "rounded"

def save_pill_font(val):
    Foundation.NSUserDefaults.standardUserDefaults().setObject_forKey_(val, PILL_FONT_KEY)

def load_pill_style():
    v = Foundation.NSUserDefaults.standardUserDefaults().stringForKey_(PILL_STYLE_KEY)
    return v if v in ("dark", "light", "auto") else "dark"

def save_pill_style(val):
    Foundation.NSUserDefaults.standardUserDefaults().setObject_forKey_(val, PILL_STYLE_KEY)
ACCENT_KEY     = "UpNextAccentFern"

ACCENT_COLORS = {
    "fern":   "#3F7D58",
    "blue":   "#007AFF",
    "red":    "#FF3B30",
    "green":  "#34C759",
    "yellow": "#FFD60A",
}

def load_accent_color():
    v = Foundation.NSUserDefaults.standardUserDefaults().stringForKey_(ACCENT_KEY)
    return v if v in ACCENT_COLORS else "fern"

def save_accent_color(name):
    Foundation.NSUserDefaults.standardUserDefaults().setObject_forKey_(name, ACCENT_KEY)

def is_system_dark():
    eff = AppKit.NSApp.effectiveAppearance()
    return eff is not None and "Dark" in str(eff.name())

def make_pill_image(title, time_str, state):
    if load_pill_font() == "mono":
        font = AppKit.NSFont.fontWithName_size_("Menlo-Regular", 10.5) or \
               AppKit.NSFont.monospacedSystemFontOfSize_weight_(10.5, AppKit.NSFontWeightRegular)
    else:
        font = AppKit.NSFont.fontWithName_size_(".AppleSystemUIFontRounded-Regular", 11) or \
               AppKit.NSFont.systemFontOfSize_weight_(11, AppKit.NSFontWeightMedium)
    dot_color  = AppKit.NSColor.colorWithRed_green_blue_alpha_(0.2, 0.78, 0.35, 1.0)
    style = load_pill_style()
    if style == "auto":
        dark = is_system_dark()
    else:
        dark = (style == "dark")
    if dark:
        text_color = AppKit.NSColor.whiteColor()
        pill_color = AppKit.NSColor.colorWithRed_green_blue_alpha_(0.1, 0.1, 0.1, 0.92)
    else:
        text_color = AppKit.NSColor.colorWithRed_green_blue_alpha_(0.1, 0.1, 0.1, 1.0)
        pill_color = AppKit.NSColor.colorWithRed_green_blue_alpha_(0.95, 0.95, 0.96, 0.95)

    body_attrs = {AppKit.NSFontAttributeName: font,
                  AppKit.NSForegroundColorAttributeName: text_color}
    body_str = Foundation.NSAttributedString.alloc().initWithString_attributes_(
                   f"{title} · {time_str}", body_attrs)

    text_size = body_str.size()
    dot_r  = 3.5          # circle radius
    dot_gap = 5.0         # gap between dot and text
    ph, pv = 8.0, 3.0

    total_w = dot_r * 2 + dot_gap + text_size.width
    H = text_size.height + pv * 2
    W = total_w + ph * 2

    img = AppKit.NSImage.alloc().initWithSize_(Foundation.NSMakeSize(W, H))
    img.lockFocus()

    # pill background
    pill = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        Foundation.NSMakeRect(0, 0, W, H), H / 2, H / 2)
    pill_color.setFill()
    pill.fill()

    # green circle dot — vertically centred in pill
    dot_cx = ph + dot_r
    dot_cy = H / 2
    dot_rect = Foundation.NSMakeRect(dot_cx - dot_r, dot_cy - dot_r, dot_r * 2, dot_r * 2)
    dot_path = AppKit.NSBezierPath.bezierPathWithOvalInRect_(dot_rect)
    dot_color.setFill()
    dot_path.fill()

    # text — baseline aligned to pv
    text_x = ph + dot_r * 2 + dot_gap
    body_str.drawInRect_(Foundation.NSMakeRect(text_x, pv, text_size.width, text_size.height))

    img.unlockFocus()
    img.setTemplate_(False)
    return img

def body_class(mode):
    if mode == "dark":  return "dark"
    if mode == "light": return ""
    return "dark" if is_system_dark() else ""

def load_appearance_mode():
    return (Foundation.NSUserDefaults.standardUserDefaults()
            .stringForKey_(APPEARANCE_KEY)) or "dark"

def save_appearance_mode(mode):
    Foundation.NSUserDefaults.standardUserDefaults().setObject_forKey_(
        mode, APPEARANCE_KEY)

# ── helpers ────────────────────────────────────────────────────────────────────

def get_first_name():
    try:
        full = str(Foundation.NSProcessInfo.processInfo().fullUserName())
        return full.split()[0] if full.strip() else "there"
    except Exception:
        return "there"

def greeting():
    h = datetime.datetime.now().hour
    if h < 12:  return "Good morning"
    if h < 17:  return "Good afternoon"
    return "Good evening"

def _esc(s):
    return (s.replace("&","&amp;").replace("<","&lt;")
             .replace(">","&gt;").replace('"',"&quot;"))

# ── HTML ───────────────────────────────────────────────────────────────────────

CSS = """
:root {
  --bg:         #E9E8DA;
  --surface:    #FFFFFF;
  --text:       #1F2A22;
  --sub:        #4F5E52;
  --outline:    #C3C5B7;
  --line:       #D2D3C5;
  --sep:        #D2D3C5;
  --hover:      rgba(31,42,34,0.06);
  --accent:     #3F7D58;
  --today-bg:   #1F2A22;
  --today-text: #E9E8DA;
  --cal-past:   #8A9588;
  --prog-bg:    #D2D3C5;
  --sel-bg:     transparent;
  --card-bg:    #FFFFFF;
  --card-shadow: transparent;
  --mono: ui-monospace, 'SF Mono', Menlo, monospace;
}
html.dark {
  --bg:         #000000;
  --surface:    #262524;
  --text:       #F1ECE6;
  --sub:        #A89E95;
  --outline:    #5A5550;
  --line:       #494643;
  --sep:        #494643;
  --hover:      rgba(241,236,230,0.07);
  --accent:     #F07A57;
  --today-bg:   #F1ECE6;
  --today-text: #000000;
  --cal-past:   #6A615A;
  --prog-bg:    #494643;
  --sel-bg:     transparent;
  --card-bg:    #262524;
  --card-shadow: transparent;
}
html, body { background: var(--bg); }
* { margin:0; padding:0; box-sizing:border-box; }
html {
  font-family: -apple-system, system-ui, sans-serif;
  background: var(--bg);
  color: var(--text);
  font-size: 13px;
  -webkit-font-smoothing: antialiased;
  user-select: none;
  width: 240px;
  height: 100%;
}
body {
  background: var(--bg);
  width: 240px;
  height: 100%;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}

/* ── header: bold title, mono date, heavy ink rule ── */
.hdr {
  flex-shrink: 0;
  margin: 0 14px 12px;
  padding: 14px 0 6px;
  border-bottom: 2.5px solid var(--text);
}
.hdr-greeting {
  font-size: 20px;
  font-weight: 700;
  letter-spacing: -0.9px;
  color: var(--text);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.hdr-greeting strong { font-weight: 700; }
.hdr-meta {
  margin-top: 3px;
  font-family: var(--mono);
  font-size: 10px;
  color: var(--sub);
  display: flex;
  align-items: center;
  gap: 5px;
}
.hdr-dot { width: 3px; height: 3px; border-radius: 50%; background: var(--sub); opacity: 0.5; }
.hdr-count { color: var(--accent); font-weight: 500; }

/* ── week strip: day letters, date circles, letter dots ── */
.cal-wrap { flex-shrink: 0; margin: 0 8px 10px; }
.cal-head { display: flex; align-items: center; gap: 6px; margin: 0 4px 6px; }
.cal-nav {
  background: none; border: 1px solid var(--outline); cursor: pointer;
  color: var(--text); font-size: 13px; line-height: 1;
  width: 20px; height: 20px; border-radius: 50%;
  padding: 0 0 2px; flex-shrink: 0;
}
.cal-nav:hover { background: var(--hover); }
.cal-month-lbl { font-family: var(--mono); font-size: 10px; font-weight: 700; letter-spacing: 0.6px; color: var(--text); flex: 1; text-align: center; }
.cal-year-row, .cal-progress-bar { display: none; }
.cal-grid { display: grid; grid-template-columns: repeat(7, 1fr); }
.sd {
  display: flex; flex-direction: column; align-items: center;
  padding: 2px 0; cursor: pointer;
}
.sd-dow { font-family: var(--mono); font-size: 9px; color: var(--sub); }
.sd.sel .sd-dow { color: var(--text); font-weight: 700; }
.sd-num {
  margin-top: 4px; width: 28px; height: 28px; border-radius: 50%;
  display: flex; align-items: center; justify-content: center;
  font-size: 13px; font-weight: 700; font-variant-numeric: tabular-nums;
  transform: scale(0.94); transition: transform 0.18s cubic-bezier(.3,1.5,.5,1), background 0.15s;
}
.sd:hover .sd-num { background: var(--hover); }
.sd.today .sd-num { position: relative; }
.sd.today .sd-num::after { content: ''; position: absolute; inset: 0; border: 1.5px solid var(--text); border-radius: 50%; box-sizing: border-box; pointer-events: none; }
.sd.today.sel .sd-num::after { display: none; }
.sd.sel .sd-num { background: var(--text); color: var(--bg); transform: scale(1); box-shadow: none; }
.sd-dots { margin-top: 7px; height: 10px; display: flex; gap: 1px; }
.sd-dots .tk-dot { width: 9px; height: 9px; font-size: 6px; }

/* ── events pane: scrollable ── */
.events-pane {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  overflow-x: hidden;
  padding-bottom: 8px;
}
.events-pane::-webkit-scrollbar { display: none; }

.events-day-lbl {
  padding: 4px 14px 4px;
  font-family: var(--mono);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.5px;
  text-transform: uppercase;
  color: var(--sub);
}
.events-day-lbl.today-lbl { display: flex; align-items: center; }
.today-pill {
  background: var(--text);
  color: var(--bg);
  border-radius: 999px;
  padding: 2px 9px;
  font-family: var(--mono);
  font-size: 10px;
  font-weight: 700;
  letter-spacing: 0.6px;
}
.sec {
  padding: 8px 14px 5px;
  font-family: var(--mono);
  font-size: 9px;
  font-weight: 700;
  letter-spacing: 0.6px;
  text-transform: uppercase;
  color: var(--sub);
  display: flex;
  align-items: center;
  gap: 6px;
}
.sec::after { content: ''; flex: 1; height: 1px; background: var(--line); }

/* ── ticket: stub, perforation, notches ── */
.row {
  display: flex; margin: 0 12px 0 0;
  animation: tk-in 0.34s cubic-bezier(.2,.8,.25,1) both;
  animation-delay: calc(var(--i, 0) * 45ms);
}
.rail { position: relative; width: 28px; flex-shrink: 0; }
.rail::before { content: ''; position: absolute; left: 13px; top: 0; bottom: 0; width: 2px; background: var(--line); }
.rail i {
  position: absolute; left: 7px; top: 24px; width: 14px; height: 14px; border-radius: 50%;
  background: var(--bg); border: 2px solid var(--c, var(--text)); z-index: 1;
}
.row.hi .rail i { background: var(--c, var(--text)); }
.row.past { opacity: 0.5; }
.tk {
  --stub: 46px;
  position: relative;
  flex: 1; min-width: 0;
  display: flex;
  align-items: stretch;
  margin: 0 0 8px;
  background: var(--surface);
  border: 0.5px solid var(--line);
  border-radius: 14px;
  overflow: hidden;
  color: var(--text);
  cursor: default;
  transition: transform 0.14s ease-out;
}
@keyframes tk-in { from { opacity: 0; transform: translateY(14px); } to { opacity: 1; transform: none; } }
.tk::before, .tk::after {
  content: ''; position: absolute; left: calc(var(--stub) - 6px);
  width: 12px; height: 12px; border-radius: 50%; background: var(--bg);
  z-index: 1;
}
.tk::before { top: -6px; }
.tk::after  { bottom: -6px; }
.tk.clickable { cursor: pointer; }
.tk.clickable:active { transform: scale(0.97); }
.tk.clickable:hover { border-color: var(--outline); }
.tk.inv { background: var(--text); border-color: var(--text); color: var(--bg); }
.tk-stub {
  position: relative;
  width: var(--stub);
  flex-shrink: 0;
  padding: 9px 0;
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 5px;
}
.tk-stub::after {
  content: ''; position: absolute; right: 0; top: 8px; bottom: 8px; width: 1.5px;
  background: repeating-linear-gradient(to bottom, var(--outline) 0 5px, transparent 5px 9px);
}
.tk.inv .tk-stub::after {
  background: repeating-linear-gradient(to bottom, rgba(233,232,218,0.4) 0 5px, transparent 5px 9px);
}
html.dark .tk.inv .tk-stub::after {
  background: repeating-linear-gradient(to bottom, rgba(0,0,0,0.4) 0 5px, transparent 5px 9px);
}
.tk-dot {
  width: 20px; height: 20px; border-radius: 50%;
  display: flex; align-items: center; justify-content: center;
  font-size: 10px; font-weight: 700; color: #fff; line-height: 1;
}
.tk-dot.dk { color: #1F2A22; }
.tk-emo { display: none; }
@keyframes go-fwd  { from { opacity: 0; transform: translateX(18px); }  to { opacity: 1; transform: none; } }
@keyframes go-back { from { opacity: 0; transform: translateX(-18px); } to { opacity: 1; transform: none; } }
.go-fwd  { animation: go-fwd  0.26s cubic-bezier(0.2, 0.8, 0.25, 1) both; }
.go-back { animation: go-back 0.26s cubic-bezier(0.2, 0.8, 0.25, 1) both; }
.tk-time { font-family: var(--mono); font-size: 10px; font-weight: 500; color: inherit; opacity: 0.85; }
.tk-body { flex: 1; min-width: 0; padding: 9px 12px 9px 12px; display: flex; flex-direction: column; justify-content: center; gap: 3px; }
.tk-title {
  white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  font-size: 13px; font-weight: 600; letter-spacing: -0.2px;
}
.tk-foot { font-family: var(--mono); font-size: 10px; opacity: 0.65; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tk-arrow { align-self: center; padding-right: 11px; font-size: 11px; opacity: 0.6; }
.tk-bar { position: absolute; left: 0; right: 0; bottom: 0; height: 2px; background: rgba(128,128,128,0.25); }
.tk-bar > i { display: block; height: 100%; background: var(--bg); opacity: 0.8; }

.sep { height: 0; margin: 0; }
.empty-msg {
  padding: 22px 16px;
  text-align: center;
  color: var(--sub);
  display: flex; flex-direction: column; align-items: center; gap: 3px;
  font-size: 11px;
}
.empty-msg b { color: var(--text); font-size: 13px; font-weight: 600; }
.empty-ic { font-size: 22px; opacity: 0.7; margin-bottom: 4px; }


/* ── wide notch layout, kept minimal: date and week strip on the left, a plain list on the right ── */
.left { display: contents; }
html.wide, html.wide body { width: 462px; }
html.wide body { flex-direction: row; padding: 2px 8px 8px 14px; gap: 16px; }
html.wide .left { display: flex; flex-direction: column; width: 214px; flex-shrink: 0; position: relative; }
html.wide .hdr { margin: 0 0 6px; padding: 6px 0 7px; border-bottom: 1px solid var(--line); }
html.wide .hdr-greeting { font-size: 15px; letter-spacing: -0.5px; }
html.wide .cal-wrap { margin: 0; }
html.wide .cal-grid { grid-template-columns: repeat(7, 30px); width: 210px; }
html.wide .cal-head { position: absolute; top: 6px; right: 0; margin: 0; gap: 0; }
html.wide .cal-month-lbl { display: none; }
html.wide .cal-nav { border: none; width: 18px; height: 18px; font-size: 16px; color: var(--sub); padding: 0 0 3px; }
html.wide .cal-nav:hover { background: none; color: var(--text); }
html.wide .sd-dow { font-size: 8.5px; }
html.wide .sd-num, html.wide .sd.sel .sd-num { transform: none; transition: background 0.15s; }
html.wide .sd-num { width: 24px; height: 24px; font-size: 12px; margin-top: 3px; font-weight: 600; }
html.wide .sd-dots { margin-top: 5px; height: 5px; gap: 2px; }
html.wide .sd-dots .tk-dot { width: 4px; height: 4px; font-size: 0; }
html.wide .events-pane { padding: 39px 0 0 0; min-width: 0; }
html.wide .events-pane { position: relative; }
html.wide .empty-msg { position: absolute; inset: 0; padding: 44px 0 0; display: flex; flex-direction: column; align-items: center; justify-content: flex-start; }
html.wide .empty-ic { display: none; }
html.wide .empty-msg .std { display: none; }
html.wide .empty-msg .nx { font: 500 10.5px var(--mono); color: var(--sub); max-width: 196px; text-align: center; line-height: 1.35; white-space: normal; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; }
html:not(.wide) .empty-msg .nx { display: none; }
html.wide .empty-msg b { font-size: 12px; white-space: nowrap; }
html.wide .events-day-lbl, html.wide .sec, html.wide .rail { display: none; }
html.wide .row { margin: 0; animation: none; }
html.wide .tk { margin: 0 0 2px; background: transparent; border: none; border-radius: 9px; min-height: 30px; align-items: center; }
html.wide .tk::before, html.wide .tk::after, html.wide .tk-stub::after { display: none; }
html.wide .tk.inv { background: var(--text); border-color: var(--text); }
html.wide .tk-stub { width: auto; flex-direction: row; gap: 7px; padding: 0 0 0 10px; }
html.wide .tk-stub .tk-dot { display: none; }
html.wide .tk-emo { display: inline; font-size: 13px; line-height: 1; }
html.wide .tk-time { font-size: 10px; opacity: 0.6; }
html.wide .tk-body { padding: 0 10px 0 8px; gap: 0; justify-content: center; }
html.wide .tk-title { font-size: 12px; font-weight: 600; white-space: normal; overflow: hidden; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; line-height: 1.25; }
html.wide .tk { height: 40px; min-height: 40px; }
html.wide .tk-stub { align-self: center; padding-top: 0; }
html.wide .tk-foot { display: none; }
html.wide .tk-bar { display: none; }
html.wide .tk-arrow { padding-right: 9px; }
html.wide .sd-dots .tk-dot { width: 4px; height: 4px; }

/* ── footer ── */
.footer { flex-shrink: 0; border-top: 1px solid var(--line); }
.foot-row { padding: 7px 16px; font-size: 12px; color: var(--sub); cursor: pointer; }
.foot-row:hover { color: var(--text); background: var(--hover); }

/* ── prefs ── */
.prefs-title {
  padding: 10px 14px 5px;
  font-family: var(--mono);
  font-size: 10px; font-weight: 700; letter-spacing: 0.5px;
  text-transform: uppercase; color: var(--sub);
}
.mode-row {
  display: flex; align-items: center;
  padding: 7px 14px; font-size: 13px;
  color: var(--text); cursor: pointer; gap: 9px;
}
.mode-row:hover { background: var(--hover); }
.mode-check {
  width: 15px; height: 15px; border-radius: 50%;
  border: 1.5px solid var(--outline); flex-shrink: 0;
}
.mode-check.on {
  border-color: var(--text); background: var(--text);
  box-shadow: inset 0 0 0 3px var(--bg);
}
"""

JS = r"""
var ALL_EVENTS = [];
var TODAY_STR = '';
var todayY = 0, todayM = 0, todayD = 0;
var curY = 0, curM = 0;
var selectedDate = null;
var MONTH_NAMES = ['January','February','March','April','May','June',
                   'July','August','September','October','November','December'];

function init(eventsJson, todayStr) {
  ALL_EVENTS = eventsJson;
  TODAY_STR  = todayStr;
  var p = todayStr.split('-');
  todayY = +p[0]; todayM = +p[1]; todayD = +p[2];
  selectDateStr(todayStr);
}

function parseD(ds) { var p = ds.split('-'); return new Date(+p[0], +p[1]-1, +p[2]); }
function fmtD(d) {
  return d.getFullYear() + '-' + String(d.getMonth()+1).padStart(2,'0') + '-' + String(d.getDate()).padStart(2,'0');
}
function shiftWeek(n) {
  var d = parseD(selectedDate); d.setDate(d.getDate() + 7*n);
  selectDateStr(fmtD(d));
}
function prevMonth() { shiftWeek(-1); }
function nextMonth() { shiftWeek(1); }

function renderCalendar() {
  var sel = parseD(selectedDate);
  var start = new Date(sel); start.setDate(sel.getDate() - sel.getDay());
  var mid = new Date(start); mid.setDate(start.getDate() + 3);
  document.getElementById('cal-month-lbl').textContent =
    MONTH_NAMES[mid.getMonth()].toUpperCase() + ' ' + mid.getFullYear();
  var DOW = ['SUN','MON','TUE','WED','THU','FRI','SAT'];
  var html = '';
  for (var i = 0; i < 7; i++) {
    var d = new Date(start); d.setDate(start.getDate() + i);
    var ds = fmtD(d);
    var seen = {}, dots = '';
    ALL_EVENTS.filter(function(e){ return e.date === ds; }).forEach(function(e){
      var L = initial(e.title), k = L + evColor(e);
      if (seen[k] || Object.keys(seen).length >= 3) return;
      seen[k] = 1;
      dots += '<span class="tk-dot'+(lum(evColor(e)) > 0.62 ? ' dk' : '')+'" style="background:'+evColor(e)+'">'+L+'</span>';
    });
    html += '<div class="sd'+(ds === TODAY_STR ? ' today' : '')+(ds === selectedDate ? ' sel' : '')
      + '" onclick="selectDateStr(\''+ds+'\')"><span class="sd-dow">'+DOW[i]+'</span>'
      + '<span class="sd-num">'+d.getDate()+'</span><div class="sd-dots">'+dots+'</div></div>';
  }
  document.getElementById('cal-grid').innerHTML = html;
}

document.addEventListener('contextmenu', function(e) {
  if (e.target.closest && e.target.closest('.tk.clickable')) return;
  e.preventDefault();
  window.webkit.messageHandlers.join.postMessage('prefs:open');
});

// swipe sideways with two fingers to change the day
(function() {
  var acc = 0, lock = false, idle = null, lastMag = 0, lastT = 0;
  window.addEventListener('wheel', function(e) {
    var ax = Math.abs(e.deltaX), ay = Math.abs(e.deltaY);
    if (ax < 0.5 || ax < ay * 0.7) return;          // mostly vertical: let the list scroll
    e.preventDefault();
    var now = Date.now();
    clearTimeout(idle);
    idle = setTimeout(function() { acc = 0; lock = false; lastMag = 0; }, 90);
    // a fresh push in the middle of the previous swipe's momentum counts as a new swipe
    if (lock && ax > lastMag * 1.6 && ax > 6 && now - lastT < 90) { lock = false; acc = 0; }
    lastMag = ax; lastT = now;
    if (lock) return;
    if (acc * e.deltaX < 0) acc = 0;                 // changed direction
    acc += e.deltaX;
    if (Math.abs(acc) > 24) {
      var d = parseD(selectedDate); d.setDate(d.getDate() + (acc > 0 ? 1 : -1));
      lock = true; acc = 0;
      selectDateStr(fmtD(d));
    }
  }, { passive: false });
})();

function selectDateStr(dateStr) {
  var dir = (typeof selectedDate === 'string' && dateStr !== selectedDate) ? (dateStr > selectedDate ? 'fwd' : 'back') : '';
  selectedDate = dateStr;
  renderCalendar();
  renderEvents(dateStr);
  if (dir) {
    ['events-pane', 'hdr-title'].forEach(function(id) {
      var el = document.getElementById(id);
      if (!el) return;
      el.classList.remove('go-fwd', 'go-back');
      void el.offsetWidth;
      el.classList.add('go-' + dir);
    });
  }
}

var EMOJI_RULES = [["🥡", ["takeout", "take-out", "takeaway", "delivery order"]], ["🍬", ["sugar", "snack", "sweets"]], ["🌿", ["stay clean", "stay sober", "sober"]], ["🌴", ["ooo", "leave", "holiday", "vacation", "closed", "off", "pto"]], ["🎉", ["party", "celebrat", "offsite", "social", "happy hour"]], ["🎓", ["bootcamp", "training", "workshop", "webinar", "onboarding", "enablement", "kt"]], ["🚀", ["kick off", "kickoff", "launch", "release"]], ["🙋", ["office hour", "q&a", "qna", "ama"]], ["💡", ["jam", "brainstorm", "ideation", "idea"]], ["📈", ["revdrop", "pipeline", "forecast", "pricing", "sales", "sdr", "gtm", "quota", "speed to close", "revenue", "marketing"]], ["🖥️", ["demo", "presentation", "present", "deck", "dry run", "walkthrough"]], ["🎤", ["interview", "panel", "keynote", "talk", "town hall", "all hands"]], ["🔍", ["review", "audit", "retro", "health", "analysis"]], ["💬", ["standup", "huddle", "sync", "catch up", "catchup", "check-in", "check in", "chat", "touch base"]], ["🤝", ["1:1", "<>", "meet", "intro", "trumpet", "partner", "customer", "client"]], ["🍽️", ["lunch", "dinner", "breakfast", "brunch", "break"]], ["🍗", ["chicken", "turkey", "poultry"]], ["🥩", ["meat", "steak", "beef", "mutton", "lamb", "pork"]], ["🐟", ["fish", "salmon", "prawn", "shrimp", "seafood"]], ["🥚", ["egg"]], ["🥛", ["milk", "curd", "yogurt", "yoghurt", "dairy", "cheese", "butter", "paneer"]], ["🍞", ["bread", "bun", "toast", "bakery"]], ["🍎", ["fruit", "apple", "banana", "mango", "orange", "grape", "berry", "berries"]], ["🥦", ["veg", "salad", "onion", "tomato", "potato", "carrot", "spinach", "greens"]], ["🍚", ["rice", "dal", "atta", "flour", "grain", "pasta", "noodle"]], ["☕", ["coffee", "tea", "chai"]], ["🍕", ["pizza", "burger", "lunch", "dinner", "breakfast", "snack", "cook", "recipe", "restaurant"]], ["🛒", ["grocer", "supermarket", "shopping"]], ["📓", ["notebook", "notepad", "diary", "journal", "book"]], ["✏️", ["pen", "pencil", "stationer", "marker", "eraser", "highlighter"]], ["📚", ["read", "library", "textbook", "study", "homework", "exam", "class", "course"]], ["🎙️", ["record", "podcast", "mic", "voiceover"]], ["🎬", ["video", "film", "shoot", "edit", "reel", "movie"]], ["💻", ["laptop", "code", "deploy", "bug", "pull request", "commit", "website", "app"]], ["📞", ["call", "phone", "ring"]], ["✉️", ["mail", "email", "reply", "inbox", "letter"]], ["📦", ["parcel", "package", "courier", "delivery", "deliver", "pickup", "ship"]], ["💳", ["pay", "bill", "invoice", "rent", "emi", "fee", "subscription", "recharge", "refund"]], ["💰", ["bank", "tax", "salary", "budget", "transfer", "invest", "loan", "insurance"]], ["💊", ["medicine", "tablet", "pill", "pharmacy", "vitamin", "dose"]], ["🩺", ["doctor", "dentist", "clinic", "hospital", "checkup", "appointment", "therapy"]], ["🏋️", ["gym", "workout", "exercise", "run", "yoga", "walk", "swim", "cycle"]], ["🧺", ["laundry", "iron", "clothes", "wash"]], ["🧹", ["clean", "sweep", "mop", "dust", "tidy"]], ["🔧", ["fix", "repair", "service", "plumber", "electrician", "mechanic"]], ["🚗", ["car", "petrol", "fuel", "drive", "parking", "uber", "taxi", "bike"]], ["✈️", ["flight", "ticket", "passport", "visa", "airport", "trip", "travel", "hotel", "pack"]], ["🎂", ["birthday", "cake", "anniversary", "party", "gift", "wedding"]], ["🌱", ["plant", "water", "garden", "flower"]], ["🐶", ["dog", "puppy", "vet", "pet", "cat"]], ["🔑", ["key", "lock", "password", "renew"]], ["📝", ["form", "sign", "submit", "document", "file", "report", "write", "draft", "notes"]], ["📅", ["meeting", "schedule", "book a", "plan"]], ["🎁", ["surprise", "present"]]];
var DOT_PALETTE = ['#4C8DF6','#E9A23B','#2FB5A3','#F07A57','#5DB86B','#5BC0EB','#E8D44D','#E5534B'];
function evColor(ev) {
  if (ev.reminder) return 'rgb(46,107,62)';
  var e = emojiFor(ev.title, '');
  if (!e) return '#8A8F98';
  for (var i = 0; i < EMOJI_RULES.length; i++) if (EMOJI_RULES[i][0] === e) return DOT_PALETTE[i % DOT_PALETTE.length];
  return '#8A8F98';
}
function emojiFor(title, fb) {
  var t = String(title || '').toLowerCase();
  var words = t.split(/[^a-z0-9]+/).filter(function(w){ return w.length; });
  for (var i = 0; i < EMOJI_RULES.length; i++) {
    var keys = EMOJI_RULES[i][1];
    for (var j = 0; j < keys.length; j++) {
      var k = keys[j], hit;
      if (/[ :<&-]/.test(k)) hit = t.indexOf(k) >= 0;
      else if (k.length <= 4) hit = words.some(function(w){ return w === k || w === k + 's' || w === k + 'ing'; });
      else hit = words.some(function(w){ return w.indexOf(k) === 0; });
      if (hit) return EMOJI_RULES[i][0];
    }
  }
  return fb || '\uD83D\uDDD3\uFE0F';
}
function esc(s) {
  return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}
function lum(c) {
  var m = /(\d+)\D+(\d+)\D+(\d+)/.exec(c || '');
  return m ? (0.299*m[1] + 0.587*m[2] + 0.114*m[3]) / 255 : 0;
}
function initial(t) {
  var m = /[A-Za-z0-9]/.exec(t || '');
  return m ? m[0].toUpperCase() : '•';
}
function hhmm(iso) {
  var d = new Date(iso);
  return String(d.getHours()).padStart(2,'0') + ':' + String(d.getMinutes()).padStart(2,'0');
}
function spoken(min) {
  if (min < 60) return min + ' min';
  var h = Math.round(min / 60 * 10) / 10;
  return h + ' hr';
}

var rowIndex = 0;

function nextHint(dateStr) {
  var nx = null;
  ALL_EVENTS.forEach(function(e){
    if (e.date > dateStr && !(e.all_day && false)) {
      if (!nx || e.date < nx.date || (e.date === nx.date && e.start_dt < nx.start_dt)) nx = e;
    }
  });
  if (!nx) return '';
  var p = nx.date.split('-');
  var d = new Date(+p[0], +p[1]-1, +p[2]);
  var lab = d.toLocaleDateString('en-US', {weekday:'short'}) + ' ' + d.getDate();
  return '<span class="nx">Next: ' + lab + ' \u00B7 ' + esc(nx.title) + '</span>';
}

function renderEvents(dateStr) {
  var tt = document.getElementById('hdr-title');
  if (tt) {
    var pp = dateStr.split('-');
    tt.textContent = new Date(+pp[0], +pp[1]-1, +pp[2]).toLocaleDateString('en-US', {month:'long', day:'numeric'});
  }
  var pane = document.getElementById('events-pane');
  if (!pane) return;
  rowIndex = 0;

  var evs = ALL_EVENTS.filter(function(e){ return e.date === dateStr; });

  var lbl = (dateStr === TODAY_STR) ? 'Today' : (function(){
    var p = dateStr.split('-');
    var d = new Date(+p[0], +p[1]-1, +p[2]);
    return d.toLocaleDateString('en-US', {weekday:'long', month:'long', day:'numeric'});
  })();

  if (evs.length === 0) {
    pane.innerHTML = '<div class="empty-msg"><div class="empty-ic">\u25A6</div><b>' + (document.documentElement.classList.contains('wide') ? (dateStr === TODAY_STR ? 'Nothing today' : 'Nothing planned') : 'No events' + (dateStr === TODAY_STR ? ' today' : ' on ' + lbl)) + '</b><span class="std">Enjoy your free time!</span>' + nextHint(dateStr) + '</div>';
    pane.scrollTop = 0;
    return;
  }

  var isToday = (dateStr === TODAY_STR);
  var html = isToday
    ? '<div class="events-day-lbl today-lbl"><span class="today-pill">TODAY</span></div>'
    : '<div class="events-day-lbl">' + lbl + '</div>';

  var wide = document.documentElement.classList.contains('wide');
  if (isToday && wide) {
    // chronological, with the page scrolled so the first event that has not finished sits at the top
    var nextW = null;
    var anyNow = evs.some(function(e){ return e.status === 'now'; });
    if (!anyNow) evs.forEach(function(e){ if (!nextW && (e.status === 'soon' || e.status === 'later')) nextW = e; });
    var anchored = false;
    evs.forEach(function(ev){
      var mode = ev.status === 'now' ? 'now' : (ev === nextW ? 'next' : (ev.status === 'past' ? 'past' : ''));
      var row = evRow(ev, mode);
      if (!anchored && ev.status !== 'past') { row = row.replace('<div class="row', '<div id="upcoming-anchor" class="row'); anchored = true; }
      html += row;
    });
  } else if (isToday) {
    var SEC_NAMES = { now: 'In progress', soon: 'Starting soon', later: 'Later today', past: 'Earlier' };
    var ORDER = ['now','soon','later','past'];
    var groups = {};
    evs.forEach(function(ev){ (groups[ev.status] = groups[ev.status]||[]).push(ev); });

    // the next ticket to start is drawn inverted, like Stub's "Next" ticket
    var nextEv = null;
    if (!groups['now']) {
      ['soon','later'].forEach(function(s){ if (!nextEv && groups[s] && groups[s].length) nextEv = groups[s][0]; });
    }

    var n = 0, anchorSet = false;
    ORDER.forEach(function(sec){
      if (!groups[sec] || !groups[sec].length) return;
      n++;
      var anchorId = (!anchorSet && sec !== 'past') ? ' id="upcoming-anchor"' : '';
      if (anchorId) anchorSet = true;
      html += '<div class="sec"'+anchorId+'>' + String(n).padStart(2,'0') + ' · ' + SEC_NAMES[sec] + '</div>';
      groups[sec].forEach(function(ev){
        var mode = sec === 'now' ? 'now' : (ev === nextEv ? 'next' : (sec === 'past' ? 'past' : ''));
        html += evRow(ev, mode);
      });
    });
  } else {
    evs.forEach(function(ev){ html += evRow(ev, ''); });
  }

  pane.innerHTML = html;
  var an = document.getElementById('upcoming-anchor');
  if (wide && isToday && an) {
    var top = an.getBoundingClientRect().top - pane.getBoundingClientRect().top + pane.scrollTop;
    pane.scrollTop = Math.max(0, top - 39);
  } else {
    pane.scrollTop = 0;
  }
}

function evRow(ev, mode) {
  var zoomLink = (ev.join_link && ev.join_link.indexOf('zoom.us') >= 0) ? ev.join_link : '';   // only Zoom is joined from here
  var inv = (mode === 'now' || mode === 'next');
  var cls = 'tk' + (inv ? ' inv' : '') + (ev.accepted ? '' : ' pending') + (zoomLink ? ' clickable' : '');
  var onclick = zoomLink ? ' onclick="window.webkit.messageHandlers.join.postMessage(\''+zoomLink+'\')"' : '';
  var dateParts = ev.date.split('-');
  var gcalUrl = 'https://calendar.google.com/calendar/r/day/'+dateParts[0]+'/'+parseInt(dateParts[1])+'/'+parseInt(dateParts[2]);
  var ctxMsg = zoomLink ? 'copy:'+zoomLink : 'prefs:open';
  var onctx = ' oncontextmenu="event.preventDefault();window.webkit.messageHandlers.join.postMessage(\''+ctxMsg+'\')"';

  var foot, bar = '';
  var nowMs = Date.now();
  var startMs = new Date(ev.start_dt).getTime();
  var endMs = new Date(ev.end_dt).getTime();
  if (mode === 'now') {
    var rem = Math.max(0, Math.round((endMs - nowMs) / 60000));
    foot = 'Now · ' + spoken(rem) + ' left';
    var pct = Math.min(100, Math.max(0, (nowMs - startMs) / Math.max(1, endMs - startMs) * 100));
    bar = '<div class="tk-bar"><i style="width:'+pct.toFixed(1)+'%"></i></div>';
  } else if (mode === 'next') {
    foot = 'Next · in ' + spoken(Math.max(1, Math.round((startMs - nowMs) / 60000)));
  } else if (ev.all_day) {
    foot = 'All day';
  } else {
    foot = ev.start + ' – ' + ev.end;
  }

  var dotCls = 'tk-dot' + (lum(ev.color) > 0.62 ? ' dk' : '');
  var stubTime = ev.all_day ? 'ALL DAY' : hhmm(ev.start_dt);
  var arrow = zoomLink ? '<span class="tk-arrow">↗</span>' : '';
  var i = Math.min(rowIndex++, 8);
  return '<div class="row'+(inv ? ' hi' : '')+(mode === 'past' ? ' past' : '')+'" style="--i:'+i+';--c:'+ev.color+'">'
    + '<div class="rail"><i></i></div>'
    + '<div class="'+cls+'"'+onclick+onctx+'>'
    + '<div class="tk-stub"><span class="'+dotCls+'" style="background:'+ev.color+'">'+(ev.reminder ? 'R' : initial(ev.title))+'</span><span class="tk-emo">'+emojiFor(ev.title, ev.reminder ? '\uD83D\uDD14' : null)+'</span>'
    + '<span class="tk-time"'+(ev.all_day ? ' style="font-size:8px"' : '')+'>'+stubTime+'</span></div>'
    + '<div class="tk-body"><span class="tk-title">'+esc(ev.title)+'</span>'
    + '<span class="tk-foot">'+foot+'</span></div>'
    + arrow + bar + '</div></div>';
}
"""

def generate_html(events, mode=None):
    if mode is None: mode = load_appearance_mode()
    bc       = body_class(mode)
    accent       = ACCENT_COLORS[load_accent_color()]
    accent_style = '' if load_accent_color() == 'fern' else f'style="--accent:{accent}"'
    now      = datetime.datetime.now()
    today    = now.date()
    today_str = today.strftime("%Y-%m-%d")
    date_str = now.strftime("%B %-d")
    name     = get_first_name()
    greet    = greeting()


    # annotate status for today's events
    for ev in events:
        if ev["date"] == today_str:
            ev["status"] = event_status_str(ev, now)
        else:
            ev["status"] = "later"

    events_json = json.dumps(events, ensure_ascii=False)

    cal_html = """<div class="cal-wrap">
  <div class="cal-head">
    <button class="cal-nav" onclick="prevMonth()">&#8249;</button>
    <span class="cal-month-lbl" id="cal-month-lbl"></span>
    <button class="cal-nav" onclick="nextMonth()">&#8250;</button>
  </div>
  <div class="cal-year-row">
    <span class="cal-year-pct" id="cal-year-pct"></span>
    <span class="cal-days-left" id="cal-days-left"></span>
  </div>
  <div class="cal-progress-bar"><div class="cal-progress-fill" id="cal-prog-fill" style="width:0%"></div></div>
  <div class="cal-grid" id="cal-grid"></div>
</div>"""

    return f"""<!DOCTYPE html>
<html class="{bc}{' wide' if NOTCH_MODE else ''}" {accent_style}><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>{CSS}</style>
</head><body>
<div class="left">
<div class="hdr">
  <div class="hdr-greeting" id="hdr-title">{date_str}</div>
</div>
{cal_html}
</div>
<div class="events-pane" id="events-pane"></div>
<script>{JS}</script>
<script>init({events_json}, '{today_str}');</script>
</body></html>"""


def generate_prefs_html(current_mode, cals=None):
    hidden = load_hidden_cals()
    def sw(on): return f'<span class="sw{" on" if on else ""}"><i></i></span>'
    cal_html = ''
    last_src = None
    for cid, ctitle, ccolor, csrc in (cals or []):
        if csrc != last_src:
            if last_src is not None:
                cal_html += '</div>'
            cal_html += f'<div class="src">{_esc(csrc)}</div><div class="card">'
            last_src = csrc
        cal_html += (f'<div class="row" onclick="tg(this,\'cal:{cid}\')">'
                     f'<span class="dot" style="background:{ccolor}"></span>'
                     f'<span class="name">{_esc(ctitle)}</span>{sw(cid not in hidden)}</div>')
    if last_src is not None:
        cal_html += '</div>'
    cal_section = f'<div class="sec">Calendars</div>{cal_html}' if cal_html else ''
    up = UPDATER[0]
    if up is not None and up.busy:
        update_row = '<div class="row"><span class="name">Updating\u2026</span><span style="margin-left:auto;font-size:11px;color:#8e8e93">Stub will restart</span></div>'
    elif up is not None and up.latest:
        update_row = (f'<div class="row" onclick="post(\'update:install\')"><span class="name" style="color:#e8825a">Update to {_esc(up.latest[0])} and restart</span>'
                      f'<span style="margin-left:auto;font-size:11px;color:#8e8e93">Now {_esc(app_version())}</span></div>')
    else:
        update_row = (f'<div class="row" onclick="post(\'update:check\')"><span class="name">Check for updates</span>'
                      f'<span style="margin-left:auto;font-size:11px;color:#8e8e93">Version {_esc(app_version())}</span></div>')
    return f"""<!DOCTYPE html>
<html><head>
<meta charset="utf-8">
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; -webkit-user-select: none; cursor: default; }}
html, body {{ background: #1c1c1e; color: #f2f2f2; font: 13px -apple-system, system-ui, sans-serif; }}
body {{ padding: 14px 14px 12px; overflow-y: auto; height: 100%; }}
body::-webkit-scrollbar {{ display: none; }}
.head {{ display: flex; align-items: baseline; justify-content: space-between; margin-bottom: 12px; }}
.head b {{ font-size: 15px; font-weight: 700; letter-spacing: -0.3px; }}
.head span {{ font: 10px ui-monospace, 'SF Mono', Menlo, monospace; color: #8e8e93; }}
.sec {{ font: 600 10px ui-monospace, 'SF Mono', Menlo, monospace; letter-spacing: 0.8px; text-transform: uppercase; color: #8e8e93; margin: 14px 2px 6px; }}
.src {{ font: 10px ui-monospace, 'SF Mono', Menlo, monospace; color: #6d6d72; margin: 8px 2px 4px; }}
.card {{ background: rgba(255,255,255,0.06); border-radius: 11px; overflow: hidden; }}
.row {{ display: flex; align-items: center; gap: 9px; padding: 9px 11px; min-height: 38px; }}
.row + .row {{ border-top: 0.5px solid rgba(255,255,255,0.08); }}
.row:hover {{ background: rgba(255,255,255,0.05); }}
.dot {{ width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; }}
.name {{ flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
.sw {{ width: 34px; height: 20px; border-radius: 10px; background: rgba(255,255,255,0.18); position: relative; flex-shrink: 0; transition: background 0.18s ease; }}
.sw i {{ position: absolute; top: 2px; left: 2px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: transform 0.18s cubic-bezier(0.3, 0.9, 0.3, 1); }}
.sw.on {{ background: #F07A57; }}
.sw.on i {{ transform: translateX(14px); }}
.quit {{ margin-top: 16px; text-align: center; padding: 9px; border-radius: 11px; background: rgba(255,255,255,0.06); color: #ff6a5f; }}
.quit:hover {{ background: rgba(255,255,255,0.1); }}
.hint {{ margin-top: 10px; text-align: center; font: 10px ui-monospace, 'SF Mono', Menlo, monospace; color: #6d6d72; }}
</style>
</head><body>
<div class="head"><b>Preferences</b><span>Stub</span></div>
{cal_section}
<div class="sec">Show</div>
<div class="card">
  <div class="row" onclick="tg(this,'reminders:toggle')"><span class="name">Reminders</span>{sw(load_show_reminders())}</div>
  <div class="row" onclick="tg(this,'allday:toggle')"><span class="name">All-day events</span>{sw(load_show_allday())}</div>
</div>
<div class="sec">General</div>
<div class="card">
  <div class="row" onclick="tg(this,'login:toggle')"><span class="name">Launch at login</span>{sw(login_enabled())}</div>
  <div class="row" onclick="tg(this,'haptics:toggle')"><span class="name">Haptic feedback</span>{sw(load_haptics())}</div>
  <div class="row" onclick="tg(this,'lockwidget:toggle')"><span class="name">Lock screen widgets</span>{sw(lock_widget_enabled())}</div>
</div>
<div class="sec">Updates</div>
<div class="card">
  {update_row}
</div>
<div class="quit" onclick="post('quit')">Quit Stub</div>
<div class="hint">Hover the notch to open</div>
<script>
function post(m) {{ window.webkit.messageHandlers.action.postMessage(m); }}
function tg(row, m) {{ row.querySelector('.sw').classList.toggle('on'); post(m); }}
</script>
</body></html>"""


PREFS_W   = 260
PREFS_H   = 522
UPDATER = [None]      # the running Updater, so the preferences page can show its state
NOTCH_MODE = True   # False = classic menu bar icon + popover
POPOVER_W = 240
MAX_POP_H = 500   # fixed height — events pane always scrolls
if NOTCH_MODE:    # Atoll's open notch is wide and short: 500 x 170 including the notch band
    POPOVER_W = 500 - 2 * 19
    MAX_POP_H = 170 - 34

# Fixed-height sections (px)
_HDR_H  = 61   # padding + greeting + meta
_CAL_H  = 185  # cal-head + progress + grid + padding

def _popover_height(events):
    return MAX_POP_H

# ── ObjC ───────────────────────────────────────────────────────────────────────

def _zoom_native_url(https_url):
    """Convert zoom.us/j/ID?pwd=X to zoommtg://zoom.us/join?action=join&confno=ID&pwd=X"""
    m = re.search(r'zoom\.us/j/(\d+)', https_url)
    if not m:
        return None
    conf = m.group(1)
    pwd_m = re.search(r'[?&]pwd=([^&]+)', https_url)
    native = f'zoommtg://zoom.us/join?action=join&confno={conf}'
    if pwd_m:
        native += f'&pwd={pwd_m.group(1)}'
    return native


def open_in_calendar(iso):
    """Show the Calendar app on the day and time of an event."""
    try:
        dt = datetime.datetime.fromisoformat(iso)
        script = (
            'tell application "Calendar"\n'
            '  activate\n'
            '  set d to current date\n'
            '  set day of d to 1\n'
            f'  set year of d to {dt.year}\n'
            f'  set month of d to {dt.month}\n'
            f'  set day of d to {dt.day}\n'
            f'  set time of d to {dt.hour * 3600 + dt.minute * 60}\n'
            '  switch view to day view\n'
            '  view calendar at d\n'
            'end tell')
        AppKit.NSAppleScript.alloc().initWithSource_(script).executeAndReturnError_(None)
    except Exception:
        pass


class JoinHandler(AppKit.NSObject):
    def userContentController_didReceiveScriptMessage_(self, uc, msg):
        url_str = str(msg.body())
        if url_str.startswith("caldate:") or url_str.startswith("x-apple-reminderkit:"):
            if url_str.startswith("caldate:"):
                open_in_calendar(url_str[8:])
            else:
                AppKit.NSWorkspace.sharedWorkspace().openURL_(Foundation.NSURL.URLWithString_(url_str))
            try:
                AppKit.NSApp.delegate()._pop.performClose_(None)
            except Exception:
                pass
            return
        if url_str == "prefs:open":
            AppKit.NSApp.delegate().menuPrefs_(None)
            return
        if url_str.startswith("copy:"):
            link = url_str[5:]
            pb = AppKit.NSPasteboard.generalPasteboard()
            pb.clearContents()
            pb.setString_forType_(link, AppKit.NSPasteboardTypeString)
            return
        if not url_str.startswith("http"):
            return
        if 'zoom.us/j/' in url_str:
            native = _zoom_native_url(url_str)
            if native:
                AppKit.NSWorkspace.sharedWorkspace().openURL_(
                    Foundation.NSURL.URLWithString_(native))
                return
        if 'teams.microsoft.com/l/meetup-join/' in url_str:
            native = 'msteams:' + url_str[len('https:'):]
            AppKit.NSWorkspace.sharedWorkspace().openURL_(
                Foundation.NSURL.URLWithString_(native))
            return
        AppKit.NSWorkspace.sharedWorkspace().openURL_(
            Foundation.NSURL.URLWithString_(url_str))


class ActionHandler(AppKit.NSObject):
    def initWithDelegate_(self, delegate):
        self = objc.super(ActionHandler, self).init()
        if self is not None:
            self._delegate = delegate
        return self

    def userContentController_didReceiveScriptMessage_(self, uc, msg):
        payload = str(msg.body())
        if payload == "quit":
            AppKit.NSApplication.sharedApplication().terminate_(None)
        elif payload == "prefs":
            self._delegate.showPrefsPanel()
        elif payload.startswith("mode:"):
            mode = payload[5:]
            save_appearance_mode(mode)
            self._delegate.applyAppearance_(mode)
            self._delegate.refreshPrefsPanel()



class PopoverVC(AppKit.NSViewController):
    def loadView(self):
        cfg = WebKit.WKWebViewConfiguration.alloc().init()
        uc  = cfg.userContentController()
        self._join_handler = JoinHandler.alloc().init()
        uc.addScriptMessageHandler_name_(self._join_handler, "join")
        self._action_handler = None

        frame = Foundation.NSMakeRect(0, 0, POPOVER_W, MAX_POP_H)
        wv = WebKit.WKWebView.alloc().initWithFrame_configuration_(frame, cfg)
        try:
            wv.setValue_forKey_(AppKit.NSColor.clearColor(), "backgroundColor")
            wv.setUnderPageBackgroundColor_(AppKit.NSColor.clearColor())
        except Exception:
            pass
        wv.setWantsLayer_(True)
        wv.layer().setCornerRadius_(12.0)
        wv.layer().setMasksToBounds_(True)
        self._wv = wv
        self._uc = uc
        self.setView_(wv)

    def setActionHandler_(self, handler):
        self._action_handler = handler
        self._uc.addScriptMessageHandler_name_(handler, "action")

    def show_events(self, events):
        html = generate_html(events)
        h    = _popover_height(events)
        if html == getattr(self, '_last_html', None):
            return h          # nothing changed: keep the loaded page
        self._last_html = html
        def update():
            self.view().setFrameSize_(Foundation.NSMakeSize(POPOVER_W, h))
            self._wv.loadHTMLString_baseURL_(html, None)
        AppKit.NSOperationQueue.mainQueue().addOperationWithBlock_(update)
        return h


class PrefsActionHandler(AppKit.NSObject):
    def initWithDelegate_(self, delegate):
        self = objc.super(PrefsActionHandler, self).init()
        if self is not None:
            self._delegate = delegate
        return self

    def userContentController_didReceiveScriptMessage_(self, uc, msg):
        payload = str(msg.body())
        if payload.startswith("mode:"):
            mode = payload[5:]
            save_appearance_mode(mode)
            self._delegate.applyAppearance_(mode)
            self._delegate.refreshPrefsPanel()
        elif payload.startswith("accent:"):
            name = payload[7:]
            if name in ACCENT_COLORS:
                save_accent_color(name)
                self._delegate.applyAppearance_(load_appearance_mode())
                self._delegate.refreshPrefsPanel()
        elif payload.startswith("cal:"):
            toggle_calendar(payload[4:])
            if self._delegate._store:
                self._delegate._events = fetch_month_events(self._delegate._store)
            self._delegate.showEvents()
        elif payload == "update:check":
            self._delegate._updater.check(True)
        elif payload == "update:install":
            self._delegate._updater.install()
        elif payload == "reminders:toggle":
            save_show_reminders(not load_show_reminders())
            if self._delegate._store:
                self._delegate._events = fetch_month_events(self._delegate._store)
            self._delegate.showEvents()
        elif payload == "allday:toggle":
            save_show_allday(not load_show_allday())
            if self._delegate._store:
                self._delegate._events = fetch_month_events(self._delegate._store)
            self._delegate.showEvents()
        elif payload == "login:toggle":
            set_login(not login_enabled())
        elif payload == "haptics:toggle":
            save_haptics(not load_haptics())
        elif payload == "lockwidget:toggle":
            Foundation.NSUserDefaults.standardUserDefaults().setBool_forKey_(not lock_widget_enabled(), LOCK_WIDGET_KEY)
            try:
                lw = self._delegate._lock
                lw.on_tick()                       # switch it on or off right away
            except Exception:
                pass
        elif payload == "quit":
            AppKit.NSApp.terminate_(None)
        elif payload.startswith("pillfont:"):
            save_pill_font(payload[9:])
            self._delegate._update_icon()
            self._delegate.refreshPrefsPanel()
        elif payload == "pillstyle:toggle":
            save_pill_style("light" if load_pill_style() != "light" else "dark")
            self._delegate._update_icon()
            self._delegate.refreshPrefsPanel()


# ── notch host ─────────────────────────────────────────────────────────────────

def notch_screen():
    for sc in AppKit.NSScreen.screens():
        try:
            if sc.safeAreaInsets().top > 0:
                return sc
        except Exception:
            pass
    return AppKit.NSScreen.mainScreen()

def has_notch(sc):
    try:
        return sc.safeAreaInsets().top > 0
    except Exception:
        return False

def screen_band(sc):
    """Height of the black strip above the content: the notch's own height, or a slim one on screens without a notch."""
    try:
        h = sc.safeAreaInsets().top
        if h > 0:
            return h
    except Exception:
        pass
    return 20.0

def notch_rect(sc):
    """(x, width, height) of the camera housing in screen coordinates, or a small top-centre target when there is none."""
    f = sc.frame()
    try:
        h = sc.safeAreaInsets().top
        if h > 0:
            l = sc.auxiliaryTopLeftArea(); r = sc.auxiliaryTopRightArea()
            w = f.size.width - l.size.width - r.size.width
            return f.origin.x + l.size.width, w, h
    except Exception:
        pass
    w = 140.0
    return f.origin.x + (f.size.width - w) / 2, w, 6.0


class NotchPanel(AppKit.NSPanel):
    def canBecomeKeyWindow(self):  return True
    def canBecomeMainWindow(self): return False


objc.loadBundle("QuartzCore", globals(), bundle_identifier="com.apple.QuartzCore")
def _bez(a, b, c, d):
    return objc.lookUpClass("CAMediaTimingFunction").functionWithControlPoints____(a, b, c, d)
SPRING_OPEN  = _bez(0.28, 1.22, 0.44, 1.0)   # a little overshoot, like Atoll's open spring
SPRING_CLOSE = _bez(0.4, 0.0, 0.2, 1.0)
EASE_OUT     = _bez(0.2, 0.0, 0.0, 1.0)

NOTCH_TOP_R = 22.0   # concave "ears" where the panel meets the top edge (Atoll / boring.notch open shape)
NOTCH_BOT_R = 32.0   # rounded bottom corners

class NotchBox(AppKit.NSView):
    """Black body in Atoll's notch shape. `progress` 0 is the notch itself, 1 is the open panel; only the drawing changes."""
    progress = 1.0
    notch_w  = 185.0
    band     = 34.0
    edge     = False   # no notch on this screen: grow out of the top edge instead of out of a notch shape

    def geometry(self):
        """(x0, y0, width, height, top radius, bottom radius) of the shape at the current progress, anchored top centre."""
        W = self.bounds().size.width
        H = self.bounds().size.height
        k = self.progress
        if self.edge:
            sw = 180.0 + (W - 180.0) * k
            sh = H * k
            tr = NOTCH_TOP_R * k
            br = min(NOTCH_BOT_R * k, sh / 2)
            return (W - sw) / 2, H - sh, sw, sh, tr, br
        tr = 6.0 + (NOTCH_TOP_R - 6.0) * k
        br = 14.0 + (NOTCH_BOT_R - 14.0) * k
        sw = (self.notch_w + 2 * 6.0) + (W - (self.notch_w + 2 * 6.0)) * k
        sh = self.band + (H - self.band) * k
        br = min(br, sh / 2)
        return (W - sw) / 2, H - sh, sw, sh, tr, br

    def drawRect_(self, rect):
        x0, y0, sw, sh, tr, br = self.geometry()
        if sh < 1.0:
            return
        P = lambda x, y: Foundation.NSMakePoint(x0 + x, y0 + y)
        path = AppKit.NSBezierPath.bezierPath()
        K = 0.62   # handle length toward the corner: longer than a circle's 0.55, so the curve eases in and out
        def corner(to, ctl):
            cur = path.currentPoint()
            path.curveToPoint_controlPoint1_controlPoint2_(
                to,
                Foundation.NSMakePoint(cur.x + K * (ctl.x - cur.x), cur.y + K * (ctl.y - cur.y)),
                Foundation.NSMakePoint(to.x  + K * (ctl.x - to.x),  to.y  + K * (ctl.y - to.y)))
        path.moveToPoint_(P(0, sh))
        corner(P(tr, sh - tr), P(tr, sh))
        path.lineToPoint_(P(tr, br))
        corner(P(tr + br, 0), P(tr, 0))
        path.lineToPoint_(P(sw - tr - br, 0))
        corner(P(sw - tr, br), P(sw - tr, 0))
        path.lineToPoint_(P(sw - tr, sh - tr))
        corner(P(sw, sh), P(sw - tr, sh))
        path.closePath()
        AppKit.NSColor.blackColor().setFill()
        path.fill()


class Ticker(AppKit.NSObject):
    """Receives display-link callbacks."""
    def initWithBlock_(self, fn):
        self = objc.super(Ticker, self).init()
        if self is not None:
            self._fn = fn
        return self
    def tick_(self, link):
        self._fn(link)


def read_battery():
    """(percent, plugged in) from pmset, or None on a Mac without a battery."""
    try:
        import subprocess
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=3).stdout
        m = re.search(r"(\d+)%;\s*([A-Za-z ]+)", out)
        if not m or "InternalBattery" not in out:
            return None
        state = m.group(2).strip().lower()
        plugged = "ac power" in out.lower() or state.startswith(("charging", "finishing", "charged"))
        return int(m.group(1)), plugged   # plugged in: charging, topped up, or held at a limit
    except Exception:
        return None


GREEN = (0.32, 0.85, 0.40)     # vivid, flat green like the system charging icon
RED = (1.0, 0.27, 0.23)


def draw_battery_icon(bx, by, bw, bh, pct, plugged, low, a=1.0, scale=2.0, phase=None):
    """The battery glyph used on the black notch: green and solid with a bolt while plugged in, a plain outline with a fill
    that follows the charge otherwise, red when low. bw includes the little terminal on the right."""
    P = Foundation.NSMakePoint
    R = Foundation.NSMakeRect
    nub = max(1.6, bw * 0.07)
    body = bw - nub - 0.8
    col = RED if low else GREEN
    ink = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(col[0], col[1], col[2], a)
    rr = bh * 0.30
    path = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(R(bx, by, body, bh), rr, rr)
    (ink if (plugged or low) else AppKit.NSColor.colorWithWhite_alpha_(0.72, a)).setFill()
    AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
        R(bx + body + 0.8, by + bh / 2 - bh * 0.17, nub, bh * 0.34), nub / 2, nub / 2).fill()
    if plugged and not low:
        ink.setFill()
        path.fill()
        if phase is not None:
            AppKit.NSGraphicsContext.saveGraphicsState()
            path.addClip()
            sx = bx - 8 + (body + 16) * phase
            AppKit.NSGradient.alloc().initWithColors_([
                AppKit.NSColor.colorWithWhite_alpha_(1.0, 0.0),
                AppKit.NSColor.colorWithWhite_alpha_(1.0, 0.26 * a),
                AppKit.NSColor.colorWithWhite_alpha_(1.0, 0.0)]).drawInRect_angle_(R(sx, by, 8.0, bh), 0.0)
            AppKit.NSGraphicsContext.restoreGraphicsState()
        # the bolt, traced from the system charging icon: green like the body, a little taller than it, with a black gap
        # cut around it, so it reads as a separate shape standing in the battery
        mx, my = bx + body / 2, by + bh / 2
        f = bh * 1.22 / 14.8
        pts = [(2.7, 7.5), (-4.85, -0.7), (-0.45, -1.33), (-1.97, -7.3), (5.9, 1.2), (1.36, 1.97)]
        bolt = AppKit.NSBezierPath.bezierPath()
        for n, (dx, dy) in enumerate(pts):
            pt = P(mx + dx * f, my + dy * f)
            bolt.moveToPoint_(pt) if n == 0 else bolt.lineToPoint_(pt)
        bolt.closePath()
        bolt.setLineJoinStyle_(AppKit.NSLineJoinStyleRound)
        bolt.setLineWidth_(max(1.6, bh * 0.24))
        AppKit.NSColor.blackColor().setStroke()
        bolt.stroke()
        ink.setFill()
        bolt.fill()
    else:
        (ink if low else AppKit.NSColor.colorWithWhite_alpha_(0.72, a)).setStroke()
        outline = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            R(bx + 0.55, by + 0.55, body - 1.1, bh - 1.1), rr - 0.5, rr - 0.5)
        outline.setLineWidth_(1.1)
        outline.stroke()
        pad = 2.0
        fw = max(bh - 2 * pad, (body - 2 * pad) * min(100, max(0, pct)) / 100.0)
        fill = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            R(bx + pad, by + pad, fw, bh - 2 * pad), max(1.0, rr - 1.4), max(1.0, rr - 1.4))
        (ink if low else AppKit.NSColor.colorWithWhite_alpha_(1.0, a)).setFill()
        fill.fill()


class BatteryView(AppKit.NSView):
    """The shelf's battery corner: the percent and a small ring that fills with the charge, on the black notch band.
    The ring is green while plugged in, white on battery, red when low."""
    def initWithFrame_(self, frame):
        self = objc.super(BatteryView, self).initWithFrame_(frame)
        if self is not None:
            self._info = None
        return self

    @objc.python_method
    def set_info(self, info):
        self._info = info
        self.setHidden_(info is None)
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        if not self._info:
            return
        pct, plugged = self._info
        b = self.bounds()
        W, H = b.size.width, b.size.height
        low = (pct <= 20 and not plugged)
        col = RED if low else (GREEN if plugged else None)
        ink = (AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(col[0], col[1], col[2], 1.0) if col else AppKit.NSColor.whiteColor())
        D, LW = 15.0, 2.3
        cx, cy = W - 4.0 - D / 2, H / 2
        r = D / 2 - LW / 2
        track = AppKit.NSBezierPath.bezierPath()
        track.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(Foundation.NSMakePoint(cx, cy), r, 0, 360)
        track.setLineWidth_(LW)
        (AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(col[0], col[1], col[2], 0.28) if col else AppKit.NSColor.colorWithWhite_alpha_(1.0, 0.25)).setStroke()
        track.stroke()
        frac = max(0.0, min(1.0, pct / 100.0))
        if frac > 0.004:
            arc = AppKit.NSBezierPath.bezierPath()
            arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                Foundation.NSMakePoint(cx, cy), r, 90, 90 - 360 * frac, True)
            arc.setLineWidth_(LW)
            arc.setLineCapStyle_(AppKit.NSLineCapStyleRound)
            ink.setStroke()
            arc.stroke()
        attrs = {AppKit.NSFontAttributeName: AppKit.NSFont.monospacedDigitSystemFontOfSize_weight_(10.5, 0.5),
                 AppKit.NSForegroundColorAttributeName: ink}
        txt = AppKit.NSString.stringWithString_(f"{pct}%")
        size = txt.sizeWithAttributes_(attrs)
        f_ = attrs[AppKit.NSFontAttributeName]
        ty = cy - f_.capHeight() / 2 + f_.descender() - 1.3      # centre the digits themselves on the ring, not the line box
        txt.drawAtPoint_withAttributes_(Foundation.NSMakePoint(cx - D / 2 - 6.0 - size.width, ty), attrs)


import math


class ChargeView(AppKit.NSView):
    """The pop-out beside the notch while charging: a battery with a moving shine on the left, the percent on the right."""
    k = 0.0          # 0 is the notch, 1 is fully extended
    phase = 0.0      # 0..1 loop of the charging shine
    pct = 0
    nw = 185.0
    edge = False     # no notch on this screen: grow out of the top edge instead of widening a notch
    scale = 2.0      # backing scale of the screen this pill is on, so everything can sit on whole device pixels
    low = False      # low-battery alert: red battery, no bolt, no shine
    nh = 33.5        # height of the notch itself; the view is a little taller so the black reaches past the screen's top edge

    def drawRect_(self, rect):
        P = Foundation.NSMakePoint
        b = self.bounds()
        W, H = b.size.width, b.size.height
        if self.edge:
            # starts as a hairline at the top edge, widens and drops down; the exit runs the same way backwards
            kh = min(1.0, self.k / 0.55)
            kh = kh * kh * (3 - 2 * kh)
            hh = self.nh * kh
            kw = min(1.0, self.k / 0.8)
            kw = 1 - (1 - kw) ** 3
            w = self.nw * 0.5 + (W - self.nw * 0.5) * kw
        else:
            hh = self.nh
            w = self.nw + (W - self.nw) * self.k
        if hh <= 0.5:
            return
        x0 = (W - w) / 2
        yb = H - hh
        # the notch's own shape: concave ears where it meets the top edge, rounded bottom corners
        TR0 = 9.0
        tr, br = min(TR0, hh * 0.3), min(14.0, hh * 0.45)
        path = AppKit.NSBezierPath.bezierPath()
        K = 0.62
        def corner(to, ctl):
            cur = path.currentPoint()
            path.curveToPoint_controlPoint1_controlPoint2_(
                to,
                Foundation.NSMakePoint(cur.x + K * (ctl.x - cur.x), cur.y + K * (ctl.y - cur.y)),
                Foundation.NSMakePoint(to.x + K * (ctl.x - to.x), to.y + K * (ctl.y - to.y)))
        path.moveToPoint_(P(x0, H))
        corner(P(x0 + tr, H - tr), P(x0 + tr, H))
        path.lineToPoint_(P(x0 + tr, yb + br))
        corner(P(x0 + tr + br, yb), P(x0 + tr, yb))
        path.lineToPoint_(P(x0 + w - tr - br, yb))
        corner(P(x0 + w - tr, yb + br), P(x0 + w - tr, yb))
        path.lineToPoint_(P(x0 + w - tr, H - tr))
        corner(P(x0 + w, H), P(x0 + w - tr, H))
        path.closePath()
        AppKit.NSColor.blackColor().setFill()
        path.fill()
        a = max(0.0, min(1.0, ((self.k - 0.8) / 0.2) if self.edge else ((self.k - 0.7) / 0.3)))   # content waits until the pill has reached it
        if a <= 0:
            return
        AppKit.NSGraphicsContext.saveGraphicsState()
        path.addClip()                                                    # and can never show outside the pill
        sn = lambda v: round(v * self.scale) / self.scale      # snap to a device pixel
        cy = H - self.nh / 2
        col = RED if self.low else GREEN
        ink = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(col[0], col[1], col[2], a)
        # left: what is happening
        label = "Low Battery" if self.low else ("Fully Charged" if self.pct >= 100 else "Charging")
        la = {AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_weight_(13.0, AppKit.NSFontWeightRegular),
              AppKit.NSForegroundColorAttributeName: AppKit.NSColor.colorWithWhite_alpha_(1.0, a)}
        ls = AppKit.NSString.stringWithString_(label)
        lz = ls.sizeWithAttributes_(la)
        lf = la[AppKit.NSFontAttributeName]
        ls.drawAtPoint_withAttributes_(P(sn(TR0 + 14.0), sn(cy - lf.capHeight() / 2 + lf.descender())), la)
        # right: the percent, then the battery
        iw, ih = 27.0, 13.0
        ix = W - TR0 - 14.0 - iw
        draw_battery_icon(sn(ix), sn(cy - ih / 2), iw, ih, self.pct, not self.low, self.low, a, self.scale,
                          phase=None if self.low else self.phase)
        pa = {AppKit.NSFontAttributeName: AppKit.NSFont.monospacedDigitSystemFontOfSize_weight_(13.0, AppKit.NSFontWeightRegular),
              AppKit.NSForegroundColorAttributeName: ink}
        ps = AppKit.NSString.stringWithString_("%d%%" % self.pct)
        pz = ps.sizeWithAttributes_(pa)
        pf = pa[AppKit.NSFontAttributeName]
        ps.drawAtPoint_withAttributes_(P(sn(ix - 8.0 - pz.width), sn(cy - pf.capHeight() / 2 + pf.descender())), pa)
        AppKit.NSGraphicsContext.restoreGraphicsState()


class ChargePill:
    """Briefly widens the notch (or hangs a small pill from the top edge) on every display."""
    EAR = 112.0
    EXPAND, HOLD, COLLAPSE = 0.38, 2.3, 0.32   # 3.0 s in all

    def __init__(self, host):
        self._host = host
        self._items = {}      # screen number -> (panel, view)
        self._timer = None

    def _item(self, sc, W, H):
        key = int(sc.deviceDescription()["NSScreenNumber"])
        it = self._items.get(key)
        if it is None:
            f = sc.frame()
            panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_screen_(
                Foundation.NSMakeRect(f.origin.x, f.origin.y, W, H),
                AppKit.NSWindowStyleMaskBorderless | (1 << 7), AppKit.NSBackingStoreBuffered, False, sc)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(AppKit.NSColor.clearColor())
            panel.setHasShadow_(False)
            panel.setLevel_(102)
            panel.setIgnoresMouseEvents_(True)
            panel.setReleasedWhenClosed_(False)
            panel.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                         | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                                         | AppKit.NSWindowCollectionBehaviorStationary)
            view = ChargeView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, W, H))
            panel.setContentView_(view)
            it = (panel, view)
            self._items[key] = it
        return it

    def show(self, pct, low=False):
        if self._host._shown:
            return
        shown = []
        for sc in AppKit.NSScreen.screens():
            f = sc.frame()
            if has_notch(sc):
                nx, nw, nh = notch_rect(sc)
            else:
                nw, nh = 120.0, 34.0          # no notch: the same pill, hung from the top edge
                nx = f.origin.x + (f.size.width - nw) / 2
            W, H = nw + 2 * self.EAR, math.ceil(nh) + 1.0
            panel, view = self._item(sc, W, H)
            scale = sc.backingScaleFactor()
            ox = round((nx + nw / 2 - W / 2) * scale) / scale
            panel.setFrame_display_(Foundation.NSMakeRect(ox, f.origin.y + f.size.height - H, W, H), False)
            view.setFrame_(Foundation.NSMakeRect(0, 0, W, H))
            view.scale = scale
            view.nw, view.nh, view.pct, view.k, view.phase = nw, nh, pct, 0.0, 0.0
            view.low = low
            view.edge = not has_notch(sc)
            panel.orderFrontRegardless()
            shown.append(view)
        if not shown:
            return
        self._stop(hide=False)
        import time as _t
        t0 = _t.time()
        total = self.EXPAND + self.HOLD + self.COLLAPSE
        def step(view):
            if self._host._shown:
                self._stop(); return
            t = _t.time() - t0
            if t >= total:
                self._stop(); return
            if t < self.EXPAND:
                u = t / self.EXPAND; k = 1 - (1 - u) ** 4
            elif t < self.EXPAND + self.HOLD:
                k = 1.0
            else:
                u = (t - self.EXPAND - self.HOLD) / self.COLLAPSE
                k = 1 - (u * u * (3 - 2 * u))
            view.k = k
            view.phase = (t % 1.3) / 1.3
            view.setNeedsDisplay_(True)
        # one display link per screen, so each pill moves in step with its own display's refresh
        self._links = []
        self._tickers = []
        fallback = False
        for v in shown:
            if hasattr(v, 'displayLinkWithTarget_selector_'):
                tk = Ticker.alloc().initWithBlock_(lambda _l, v=v: step(v))
                link = v.displayLinkWithTarget_selector_(tk, objc.selector(tk.tick_, signature=b'v@:@'))
                link.addToRunLoop_forMode_(Foundation.NSRunLoop.mainRunLoop(), Foundation.NSRunLoopCommonModes)
                self._tickers.append(tk); self._links.append(link)
            else:
                fallback = True
        if fallback:
            self._timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(1 / 60.0, True, lambda _t_: [step(v) for v in shown])
            Foundation.NSRunLoop.mainRunLoop().addTimer_forMode_(self._timer, Foundation.NSRunLoopCommonModes)

    def _stop(self, hide=True):
        if self._timer is not None:
            self._timer.invalidate(); self._timer = None
        for link in getattr(self, '_links', []):
            link.invalidate()
        self._links = []
        if hide:
            for panel, _v in self._items.values():
                panel.orderOut_(None)


def watch_power(callback):
    """Calls callback() on the main thread whenever the power source or charge changes."""
    try:
        import ctypes
        iok = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        CB = ctypes.CFUNCTYPE(None, ctypes.c_void_p)
        cb = CB(lambda ctx: callback())
        iok.IOPSNotificationCreateRunLoopSource.restype = ctypes.c_void_p
        iok.IOPSNotificationCreateRunLoopSource.argtypes = [CB, ctypes.c_void_p]
        src = iok.IOPSNotificationCreateRunLoopSource(cb, None)
        cf.CFRunLoopGetMain.restype = ctypes.c_void_p
        cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        mode = ctypes.c_void_p.in_dll(cf, "kCFRunLoopCommonModes")
        cf.CFRunLoopAddSource(cf.CFRunLoopGetMain(), src, mode)
        return (cb, src)       # keep both alive
    except Exception:
        t = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(3.0, True, lambda _t: callback())
        return t

def lock_log(msg):
    """Append to ~/Library/Logs/Stub-lock.log so a lock screen problem can be diagnosed afterwards."""
    try:
        with open(os.path.expanduser("~/Library/Logs/Stub-lock.log"), "a") as fh:
            fh.write(datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:
        pass


EMOJI_RULES_PY = [["🥡", ["takeout", "take-out", "takeaway", "delivery order"]], ["🍬", ["sugar", "snack", "sweets"]], ["🌿", ["stay clean", "stay sober", "sober"]], ["🌴", ["ooo", "leave", "holiday", "vacation", "closed", "off", "pto"]], ["🎉", ["party", "celebrat", "offsite", "social", "happy hour"]], ["🎓", ["bootcamp", "training", "workshop", "webinar", "onboarding", "enablement", "kt"]], ["🚀", ["kick off", "kickoff", "launch", "release"]], ["🙋", ["office hour", "q&a", "qna", "ama"]], ["💡", ["jam", "brainstorm", "ideation", "idea"]], ["📈", ["revdrop", "pipeline", "forecast", "pricing", "sales", "sdr", "gtm", "quota", "speed to close", "revenue", "marketing"]], ["🖥️", ["demo", "presentation", "present", "deck", "dry run", "walkthrough"]], ["🎤", ["interview", "panel", "keynote", "talk", "town hall", "all hands"]], ["🔍", ["review", "audit", "retro", "health", "analysis"]], ["💬", ["standup", "huddle", "sync", "catch up", "catchup", "check-in", "check in", "chat", "touch base"]], ["🤝", ["1:1", "<>", "meet", "intro", "trumpet", "partner", "customer", "client"]], ["🍽️", ["lunch", "dinner", "breakfast", "brunch", "break"]], ["🍗", ["chicken", "turkey", "poultry"]], ["🥩", ["meat", "steak", "beef", "mutton", "lamb", "pork"]], ["🐟", ["fish", "salmon", "prawn", "shrimp", "seafood"]], ["🥚", ["egg"]], ["🥛", ["milk", "curd", "yogurt", "yoghurt", "dairy", "cheese", "butter", "paneer"]], ["🍞", ["bread", "bun", "toast", "bakery"]], ["🍎", ["fruit", "apple", "banana", "mango", "orange", "grape", "berry", "berries"]], ["🥦", ["veg", "salad", "onion", "tomato", "potato", "carrot", "spinach", "greens"]], ["🍚", ["rice", "dal", "atta", "flour", "grain", "pasta", "noodle"]], ["☕", ["coffee", "tea", "chai"]], ["🍕", ["pizza", "burger", "lunch", "dinner", "breakfast", "snack", "cook", "recipe", "restaurant"]], ["🛒", ["grocer", "supermarket", "shopping"]], ["📓", ["notebook", "notepad", "diary", "journal", "book"]], ["✏️", ["pen", "pencil", "stationer", "marker", "eraser", "highlighter"]], ["📚", ["read", "library", "textbook", "study", "homework", "exam", "class", "course"]], ["🎙️", ["record", "podcast", "mic", "voiceover"]], ["🎬", ["video", "film", "shoot", "edit", "reel", "movie"]], ["💻", ["laptop", "code", "deploy", "bug", "pull request", "commit", "website", "app"]], ["📞", ["call", "phone", "ring"]], ["✉️", ["mail", "email", "reply", "inbox", "letter"]], ["📦", ["parcel", "package", "courier", "delivery", "deliver", "pickup", "ship"]], ["💳", ["pay", "bill", "invoice", "rent", "emi", "fee", "subscription", "recharge", "refund"]], ["💰", ["bank", "tax", "salary", "budget", "transfer", "invest", "loan", "insurance"]], ["💊", ["medicine", "tablet", "pill", "pharmacy", "vitamin", "dose"]], ["🩺", ["doctor", "dentist", "clinic", "hospital", "checkup", "appointment", "therapy"]], ["🏋️", ["gym", "workout", "exercise", "run", "yoga", "walk", "swim", "cycle"]], ["🧺", ["laundry", "iron", "clothes", "wash"]], ["🧹", ["clean", "sweep", "mop", "dust", "tidy"]], ["🔧", ["fix", "repair", "service", "plumber", "electrician", "mechanic"]], ["🚗", ["car", "petrol", "fuel", "drive", "parking", "uber", "taxi", "bike"]], ["✈️", ["flight", "ticket", "passport", "visa", "airport", "trip", "travel", "hotel", "pack"]], ["🎂", ["birthday", "cake", "anniversary", "party", "gift", "wedding"]], ["🌱", ["plant", "water", "garden", "flower"]], ["🐶", ["dog", "puppy", "vet", "pet", "cat"]], ["🔑", ["key", "lock", "password", "renew"]], ["📝", ["form", "sign", "submit", "document", "file", "report", "write", "draft", "notes"]], ["📅", ["meeting", "schedule", "book a", "plan"]], ["🎁", ["surprise", "present"]]]   # same list as EMOJI_RULES in the popover script; keep in sync


def emoji_for(title):
    """Same matching as emojiFor() in the popover script."""
    t = str(title or "").lower()
    words = [w for w in re.split(r"[^a-z0-9]+", t) if w]
    for emoji, keys in EMOJI_RULES_PY:
        for k in keys:
            if re.search(r"[ :<&-]", k):
                hit = k in t
            elif len(k) <= 4:
                hit = any(w in (k, k + "s", k + "ing") for w in words)
            else:
                hit = any(w.startswith(k) for w in words)
            if hit:
                return emoji
    return "\U0001F5D3\uFE0F"


LOCK_WIDGET_KEY = "UpNextLockWidget"      # defaults key: set to NO to hide the lock screen widget


def lock_widget_enabled():
    ud = Foundation.NSUserDefaults.standardUserDefaults()
    return ud.objectForKey_(LOCK_WIDGET_KEY) is None or bool(ud.boolForKey_(LOCK_WIDGET_KEY))


def session_locked():
    """True while the screen is locked (the session dictionary carries CGSSessionScreenIsLocked)."""
    try:
        import ctypes
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGSessionCopyCurrentDictionary.restype = ctypes.c_void_p
        ptr = cg.CGSessionCopyCurrentDictionary()
        if not ptr:
            return False
        d = objc.objc_object(c_void_p=ptr)
        return bool(d.get("CGSSessionScreenIsLocked", 0))
    except Exception:
        return False


SAVER_OWNERS = ("ScreenSaverEngine", "legacyScreenSaver", "ScreenSaver")
SAVER_FLAG = [False]      # set by the screensaver start and stop notifications


def saver_signal():
    """Why the screensaver looks active, or "" if it does not. Several independent signals, because the engine is not always
    registered as an app when macOS starts it by itself after idle (starting it by hand does register it)."""
    if SAVER_FLAG[0]:
        return "notification: screensaver started"
    try:
        for a in AppKit.NSWorkspace.sharedWorkspace().runningApplications():
            bid = str(a.bundleIdentifier() or "")
            if bid in ("com.apple.ScreenSaver.Engine", "com.apple.screensaver") or str(a.localizedName() or "") in SAVER_OWNERS:
                return "app " + bid
    except Exception:
        pass
    try:
        import ctypes
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
        cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        raw = cg.CGWindowListCopyWindowInfo(1, 0)               # on-screen windows of every process
        if raw:
            try:
                found = ""
                for w in objc.objc_object(c_void_p=raw):
                    owner = str(w.get("kCGWindowOwnerName") or "")
                    layer = int(w.get("kCGWindowLayer") or 0)
                    if owner in SAVER_OWNERS or (owner == "WallpaperAgent" and layer > 0):   # the desktop picture itself sits far below layer 0
                        found = "window %s layer %d" % (owner, layer)
                        break
                if found:
                    return found
            finally:
                cf.CFRelease(raw)
    except Exception:
        pass
    try:
        import subprocess
        if subprocess.run(["/usr/bin/pgrep", "-x", "ScreenSaverEngine"], capture_output=True, timeout=2).returncode == 0:
            return "process ScreenSaverEngine"
    except Exception:
        pass
    return ""


def saver_active():
    """True while the screensaver is running."""
    return bool(saver_signal())


class SkyLight:
    """The few private SkyLight calls that put a window in a space above the lock screen."""
    def __init__(self):
        import ctypes
        self.c = ctypes
        self.lib = ctypes.CDLL("/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight")
        L = self.lib
        L.SLSMainConnectionID.restype = ctypes.c_int
        L.SLSSpaceCreate.restype = ctypes.c_uint64
        L.SLSSpaceCreate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        L.SLSSpaceSetAbsoluteLevel.argtypes = [ctypes.c_int, ctypes.c_uint64, ctypes.c_int]
        L.SLSShowSpaces.argtypes = [ctypes.c_int, ctypes.c_void_p]
        L.SLSHideSpaces.argtypes = [ctypes.c_int, ctypes.c_void_p]
        L.SLSSpaceAddWindowsAndRemoveFromSpaces.argtypes = [ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        L.SLSSpaceDestroy.argtypes = [ctypes.c_int, ctypes.c_uint64]
        self.cid = L.SLSMainConnectionID()

    def _arr(self, items):
        a = Foundation.NSArray.arrayWithArray_(items)
        return a, objc.pyobjc_id(a)

    def make_space(self, level=400):
        sp = self.lib.SLSSpaceCreate(self.cid, 1, None)
        self.lib.SLSSpaceSetAbsoluteLevel(self.cid, sp, level)
        keep, ptr = self._arr([Foundation.NSNumber.numberWithUnsignedLongLong_(sp)])
        self.lib.SLSShowSpaces(self.cid, ptr)
        return sp

    def add_window(self, sp, win_number):
        keep, ptr = self._arr([Foundation.NSNumber.numberWithInt_(int(win_number))])
        self.lib.SLSSpaceAddWindowsAndRemoveFromSpaces(self.cid, sp, ptr, 7)

    def drop_space(self, sp):
        try:
            keep, ptr = self._arr([Foundation.NSNumber.numberWithUnsignedLongLong_(sp)])
            self.lib.SLSHideSpaces(self.cid, ptr)
            self.lib.SLSSpaceDestroy(self.cid, sp)
        except Exception:
            pass


WEATHER_KEY = "UpNextWeatherCache"


class LocDelegate(AppKit.NSObject):
    """CoreLocation delegate (the framework is loaded by hand, so the method signatures are spelled out)."""
    def initWithOwner_(self, owner):
        self = objc.super(LocDelegate, self).init()
        if self is not None:
            self.owner = owner
        return self

    @objc.signature(b"v@:@@")
    def locationManager_didUpdateLocations_(self, mgr, locs):
        if locs and len(locs):
            self.owner.got_location(locs[len(locs) - 1])

    @objc.signature(b"v@:@@")
    def locationManager_didFailWithError_(self, mgr, err):
        self.owner._log("weather: location error %r" % (str(err),))

    @objc.signature(b"v@:@")
    def locationManagerDidChangeAuthorization_(self, mgr):
        self.owner.auth_changed()


class WeatherService:
    """Local weather for the lock screen: the Mac's own location (CoreLocation), city name from Apple's geocoder,
    temperature and conditions from Open-Meteo (no account or key). Keeps a cache so the lock screen always has something."""
    SYMBOLS = {0: ("sun.max", "moon.stars"), 1: ("sun.max", "moon.stars"), 2: ("cloud.sun", "cloud.moon"), 3: ("cloud", "cloud"),
               45: ("cloud.fog", "cloud.fog"), 48: ("cloud.fog", "cloud.fog"), 51: ("cloud.drizzle", "cloud.drizzle"),
               53: ("cloud.drizzle", "cloud.drizzle"), 55: ("cloud.drizzle", "cloud.drizzle"), 56: ("cloud.sleet", "cloud.sleet"),
               57: ("cloud.sleet", "cloud.sleet"), 61: ("cloud.rain", "cloud.rain"), 63: ("cloud.rain", "cloud.rain"),
               65: ("cloud.heavyrain", "cloud.heavyrain"), 66: ("cloud.sleet", "cloud.sleet"), 67: ("cloud.sleet", "cloud.sleet"),
               71: ("snowflake", "snowflake"), 73: ("snowflake", "snowflake"), 75: ("snowflake", "snowflake"), 77: ("snowflake", "snowflake"),
               80: ("cloud.rain", "cloud.rain"), 81: ("cloud.heavyrain", "cloud.heavyrain"), 82: ("cloud.heavyrain", "cloud.heavyrain"),
               85: ("snowflake", "snowflake"), 86: ("snowflake", "snowflake"), 95: ("cloud.bolt.rain", "cloud.bolt.rain"),
               96: ("cloud.bolt.rain", "cloud.bolt.rain"), 99: ("cloud.bolt.rain", "cloud.bolt.rain")}

    def __init__(self, on_update=None, log=None):
        self._on_update = on_update
        self._log = log or (lambda m: None)
        self.temp = self.code = self.city = None
        self.lo = self.hi = None
        self.is_day = True
        self.lat = self.lon = None
        self._mgr = self._delegate = None
        c = Foundation.NSUserDefaults.standardUserDefaults().dictionaryForKey_(WEATHER_KEY)
        if c:
            try:
                self.temp, self.code, self.city = c.get("temp"), c.get("code"), c.get("city")
                self.is_day = bool(c.get("day", True))
                self.lat, self.lon = c.get("lat"), c.get("lon")
                self.lo, self.hi = c.get("lo"), c.get("hi")
            except Exception:
                pass
        try:
            if Foundation.NSUserDefaults.standardUserDefaults().boolForKey_("UpNextNoLocation"):
                raise RuntimeError("location disabled by UpNextNoLocation (used by test scripts)")
            ns = {}
            objc.loadBundle("CoreLocation", ns, bundle_path="/System/Library/Frameworks/CoreLocation.framework")
            objc.registerMetaDataForSelector(b"CLLocation", b"coordinate", {"retval": {"type": b"{CLLocationCoordinate2D=dd}"}})
            objc.registerMetaDataForSelector(b"CLGeocoder", b"reverseGeocodeLocation:completionHandler:", {"arguments": {3: {
                "callable": {"retval": {"type": b"v"}, "arguments": {0: {"type": b"^v"}, 1: {"type": b"@"}, 2: {"type": b"@"}}}}}})
            self._delegate = LocDelegate.alloc().initWithOwner_(self)
            self._mgr = objc.lookUpClass("CLLocationManager").alloc().init()
            self._mgr.setDelegate_(self._delegate)
            self._mgr.setDesiredAccuracy_(3000.0)
            self.auth_changed()
        except Exception as e:
            self._log("weather: location unavailable: %r" % (e,))
        self._t1 = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(1800.0, True, lambda _t: self._ask())
        self._t2 = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(900.0, True, lambda _t: self._fetch())
        if self.lat is not None:
            self._fetch()

    @objc.python_method
    def _ask(self):
        try:
            if self._mgr is not None and int(self._mgr.authorizationStatus()) in (3, 4):
                self._mgr.requestLocation()
        except Exception as e:
            self._log("weather: request failed: %r" % (e,))

    @objc.python_method
    def auth_changed(self):
        try:
            st = int(self._mgr.authorizationStatus())
        except Exception:
            return
        self._log("weather: location authorization status %d" % st)
        if st == 0:
            self._mgr.requestWhenInUseAuthorization()
        elif st in (3, 4):
            self._mgr.requestLocation()

    @objc.python_method
    def got_location(self, loc):
        try:
            c = loc.coordinate()
            self.lat, self.lon = float(c[0]), float(c[1])
        except Exception as e:
            self._log("weather: could not read coordinate: %r" % (e,))
            return
        try:
            def done(marks, err):
                try:
                    if marks and len(marks):
                        city = marks[0].locality() or marks[0].name()
                        if city:
                            self.city = str(city)
                            self._save()
                            self._changed()
                except Exception:
                    pass
            objc.lookUpClass("CLGeocoder").alloc().init().reverseGeocodeLocation_completionHandler_(loc, done)
        except Exception as e:
            self._log("weather: geocoder failed: %r" % (e,))
        self._fetch()

    @objc.python_method
    def _fetch(self):
        if self.lat is None:
            return
        import threading
        lat, lon = self.lat, self.lon
        def work():
            try:
                import urllib.request
                url = ("https://api.open-meteo.com/v1/forecast?latitude=%.3f&longitude=%.3f"
                       "&current=temperature_2m,weather_code,is_day&daily=temperature_2m_max,temperature_2m_min&forecast_days=1&timezone=auto" % (lat, lon))
                with urllib.request.urlopen(url, timeout=12) as r:
                    data = json.loads(r.read().decode("utf-8"))
                cur = data.get("current", {})
                t, code, day = cur.get("temperature_2m"), cur.get("weather_code"), cur.get("is_day", 1)
                dl = data.get("daily", {})
                lo_ = (dl.get("temperature_2m_min") or [None])[0]
                hi_ = (dl.get("temperature_2m_max") or [None])[0]
            except Exception as e:
                self._log("weather: fetch failed: %r" % (e,))
                return
            def apply():
                if t is not None:
                    self.temp, self.code, self.is_day = float(t), int(code or 0), bool(day)
                    self.lo = float(lo_) if lo_ is not None else None
                    self.hi = float(hi_) if hi_ is not None else None
                    self._save()
                    self._changed()
            Foundation.NSOperationQueue.mainQueue().addOperationWithBlock_(apply)
        threading.Thread(target=work, daemon=True).start()

    @objc.python_method
    def _save(self):
        Foundation.NSUserDefaults.standardUserDefaults().setObject_forKey_(
            {"temp": self.temp, "code": self.code, "city": self.city or "", "day": bool(self.is_day),
             "lat": self.lat, "lon": self.lon, "lo": self.lo if self.lo is not None else 0.0, "hi": self.hi if self.hi is not None else 0.0}, WEATHER_KEY)

    @objc.python_method
    def _changed(self):
        if self._on_update:
            self._on_update()

    @objc.python_method
    def snapshot(self):
        """(temperature text, SF Symbol name, city) or None until the first reading."""
        if self.temp is None:
            return None
        pair = self.SYMBOLS.get(int(self.code or 0), ("cloud", "cloud"))
        return ("%d\u00b0" % round(self.temp), pair[0] if self.is_day else pair[1], self.city or "", self.temp, self.lo, self.hi)


class LockView(AppKit.NSView):
    """Battery ring with a laptop glyph and the percent beneath it, then the next event, centred, no background."""
    def initWithFrame_(self, frame):
        self = objc.super(LockView, self).initWithFrame_(frame)
        if self is not None:
            self.batt = None
            self.line1 = "Nothing planned"
            self.line2 = ""
            self.weather = None
            self.event = None          # (title, start, end) of the next event
            self.phase = 0.0           # 0..1 loop of the charging shimmer
        return self

    def isOpaque(self):
        return False

    def drawRect_(self, rect):
        """Ring gauges: battery (icon inside, percent below), weather (temperature inside, low and high below)."""
        import math
        b = self.bounds()
        W, H = b.size.width, b.size.height
        white = AppKit.NSColor.whiteColor()
        sh = AppKit.NSShadow.alloc().init()
        sh.setShadowColor_(AppKit.NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.35))
        sh.setShadowBlurRadius_(5.0)
        sh.setShadowOffset_(Foundation.NSMakeSize(0, -1))
        sh.set()
        red = AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(1.0, 0.34, 0.30, 1.0)
        green = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(0.188, 0.820, 0.345, 1.0)     # #30D158
        D, LW = 46.0, 4.5                                  # ring diameter and stroke
        cy = H - 5.0 - D / 2                               # ring centre
        pct, plugged = self.batt if self.batt else (None, False)
        w = self.weather
        gap = 44.0
        n = 2 if w else 1
        x0 = (W - (n * D + (n - 1) * gap)) / 2
        ink = lambda a_: AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, a_)

        def ring(cx, frac, color, shimmer=False):
            r = D / 2 - LW / 2
            track = AppKit.NSBezierPath.bezierPath()
            track.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_(Foundation.NSMakePoint(cx, cy), r, 0, 360)
            track.setLineWidth_(LW)
            (color.colorWithAlphaComponent_(0.28) if color is not white else ink(0.25)).setStroke()
            track.stroke()
            frac = max(0.0, min(1.0, frac))
            if frac > 0.004:
                arc = AppKit.NSBezierPath.bezierPath()
                arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                    Foundation.NSMakePoint(cx, cy), r, 90, 90 - 360 * frac, True)
                arc.setLineWidth_(LW)
                arc.setLineCapStyle_(AppKit.NSLineCapStyleRound)
                color.setStroke()
                arc.stroke()
                if shimmer:
                    # a bright patch travelling along the filled part of the ring while charging
                    total = 360.0 * frac
                    head = self.phase * (total + 80.0) - 40.0
                    for k in range(16):
                        a0 = head - 40.0 + k * 5.0
                        bump = math.sin(math.pi * k / 15.0)
                        a1 = min(total, a0 + 5.4)
                        a0 = max(0.0, a0)
                        if a1 <= a0 or bump <= 0.05:
                            continue
                        seg = AppKit.NSBezierPath.bezierPath()
                        seg.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                            Foundation.NSMakePoint(cx, cy), r, 90 - a0, 90 - a1, True)
                        seg.setLineWidth_(LW)
                        AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.45 * bump).setStroke()
                        seg.stroke()

        def text(t, size, weight, color, cx, y):
            at = {AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_weight_(size, weight),
                  AppKit.NSForegroundColorAttributeName: color}
            sz = Foundation.NSString.stringWithString_(t).sizeWithAttributes_(at)
            Foundation.NSString.stringWithString_(t).drawAtPoint_withAttributes_(
                Foundation.NSMakePoint(cx - sz.width / 2, y - sz.height / 2), at)

        # battery
        cx = x0 + D / 2
        low = pct is not None and pct <= 20 and not plugged
        mid = pct is not None and pct <= 40 and not plugged and not low
        amber = AppKit.NSColor.colorWithSRGBRed_green_blue_alpha_(1.0, 0.624, 0.039, 1.0)     # #FF9F0A, 21 to 40 percent unplugged
        ring(cx, (pct or 0) / 100.0, red if low else (amber if mid else green), shimmer=bool(plugged))
        try:
            img = AppKit.NSImage.imageWithSystemSymbolName_accessibilityDescription_("bolt.fill" if plugged else "laptopcomputer", None)
            cfg = AppKit.NSImageSymbolConfiguration.configurationWithPointSize_weight_(14.0 if plugged else 15.0, AppKit.NSFontWeightRegular)
            cfg = cfg.configurationByApplyingConfiguration_(
                AppKit.NSImageSymbolConfiguration.configurationWithHierarchicalColor_(red if low else white))
            img = img.imageWithSymbolConfiguration_(cfg)
            sz = img.size()
            img.drawInRect_(Foundation.NSMakeRect(cx - sz.width / 2, cy - sz.height / 2, sz.width, sz.height))
        except Exception:
            pass
        text(("%d%%" % pct) if pct is not None else "--", 14.0, 0.5, red if low else ink(0.92), cx, cy - D / 2 - 11.0)
        # weather
        if w:
            wtemp, _wsym, _wcity, cur, lo, hi = w
            cx = x0 + (n - 1) * (D + gap) + D / 2
            span_ = (hi - lo) if (lo is not None and hi is not None and hi - lo > 0.5) else None
            # gauge arc (270 degrees, open at the bottom): cyan when cool through green to orange when warm, a white knob at now
            r_ = D / 2 - LW / 2
            def tcol(t):
                stops = [(0.392, 0.824, 1.0), (0.188, 0.820, 0.345), (1.0, 0.624, 0.039)]     # #64D2FF, #30D158, #FF9F0A
                t = max(0.0, min(1.0, t)) * 2
                i = min(1, int(t)); f = t - i
                a_, b_ = stops[i], stops[i + 1]
                return AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    a_[0] + (b_[0] - a_[0]) * f, a_[1] + (b_[1] - a_[1]) * f, a_[2] + (b_[2] - a_[2]) * f, 1.0)
            tr = AppKit.NSBezierPath.bezierPath()
            tr.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                Foundation.NSMakePoint(cx, cy), r_, 225, -45, True)
            tr.setLineWidth_(LW); tr.setLineCapStyle_(AppKit.NSLineCapStyleRound)
            ink(0.22).setStroke(); tr.stroke()
            steps = 54
            for k in range(steps):
                a0 = 225 - 270.0 * k / steps
                a1 = 225 - 270.0 * (k + 1) / steps - 0.6
                sg = AppKit.NSBezierPath.bezierPath()
                sg.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                    Foundation.NSMakePoint(cx, cy), r_, a0, a1, True)
                sg.setLineWidth_(LW)
                if k == 0 or k == steps - 1:
                    sg.setLineCapStyle_(AppKit.NSLineCapStyleRound)
                tcol((k + 0.5) / steps).setStroke(); sg.stroke()
            fr = ((cur - lo) / span_) if span_ else 0.5
            ang = math.radians(225 - 270.0 * max(0.0, min(1.0, fr)))
            kx, ky = cx + r_ * math.cos(ang), cy + r_ * math.sin(ang)
            white.setFill()
            AppKit.NSBezierPath.bezierPathWithOvalInRect_(Foundation.NSMakeRect(kx - 4.2, ky - 4.2, 8.4, 8.4)).fill()
            text(wtemp, 13.5, 0.55, white, cx, cy)
            if span_:
                text("%d\u00b0" % round(lo), 12.5, 0.4, ink(0.75), cx - D / 2 + 5.0, cy - D / 2 - 11.0)
                text("%d\u00b0" % round(hi), 12.5, 0.4, ink(0.75), cx + D / 2 - 5.0, cy - D / 2 - 11.0)


def card_texts(title, st, en, now):
    """Title and the time line shown on the event card."""
    def span(secs):
        m = max(1, int(secs / 60))
        return ("%dh %dm" % (m // 60, m % 60)) if m >= 60 and m % 60 else ("%dh" % (m // 60) if m >= 60 else "%dm" % m)
    rng = "%s \u2013 %s" % (st.strftime("%-I:%M %p"), en.strftime("%-I:%M %p"))
    if st.date() != now.date():
        rng = ("Tomorrow" if st.date() == now.date() + datetime.timedelta(days=1) else st.strftime("%a %-d %b")) + " \u2022 " + rng
    left = ("%s left" % span((en - now).total_seconds())) if st <= now else ("in " + span((st - now).total_seconds()))
    return title, rng + " \u2022 " + left


class LockCard(AppKit.NSView):
    """Glass card like the music widget: calendar tile, title, time, and a progress bar with start and time left."""
    def initWithFrame_(self, frame):
        self = objc.super(LockCard, self).initWithFrame_(frame)
        if self is not None:
            self.info = None
            self.glass = False
        return self

    def isOpaque(self):
        return False

    ROW = 76.0

    def drawRect_(self, rect):
        if not self.info:
            return
        b = self.bounds()
        W, H = b.size.width, b.size.height
        white = AppKit.NSColor.whiteColor()
        soft = AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.65)
        R = 16.0
        # smoky dark glass, the recipe of the Battery Bricks "Glass 4x2" widget: near-black pane, a white sheen fading down,
        # a soft highlight top left, and a thin rim that is bright where light hits
        def C(r, g, b_, a_):
            return AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(r / 255.0, g / 255.0, b_ / 255.0, a_)
        shape = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(Foundation.NSMakeRect(0, 0, W, H), R, R)
        u = min(W, H * 1.2)
        AppKit.NSGraphicsContext.saveGraphicsState()
        shape.addClip()
        C(12, 12, 12, 0.45).setFill()          # neutral black, lighter so the wallpaper shows through
        AppKit.NSBezierPath.fillRect_(Foundation.NSMakeRect(0, 0, W, H))
        AppKit.NSGradient.alloc().initWithColors_atLocations_colorSpace_(
            [C(255, 255, 255, 0.075), C(255, 255, 255, 0.02), C(255, 255, 255, 0.04)], [0.0, 0.55, 1.0],
            AppKit.NSColorSpace.genericRGBColorSpace()).drawInRect_angle_(Foundation.NSMakeRect(0, 0, W, H), -90.0)
        hl = Foundation.NSMakePoint(W * 0.3, H * 1.08)
        AppKit.NSGradient.alloc().initWithStartingColor_endingColor_(C(255, 255, 255, 0.16), C(255, 255, 255, 0.0)
            ).drawFromCenter_radius_toCenter_radius_options_(hl, 0.0, hl, u * 0.45, 0)
        AppKit.NSGraphicsContext.restoreGraphicsState()
        # no rim lighting: the border is just the card colour
        def span(secs):
            m = max(1, int(secs / 60))
            return ("%dh %dm" % (m // 60, m % 60)) if m >= 60 and m % 60 else ("%dh" % (m // 60) if m >= 60 else "%dm" % m)
        para = AppKit.NSMutableParagraphStyle.alloc().init()
        para.setLineBreakMode_(AppKit.NSLineBreakByTruncatingTail)
        for i, (title, st, en, now) in enumerate(self.info):
            top = H - 12.0 - i * self.ROW                       # top edge of this row
            if i:
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).setFill()
                AppKit.NSBezierPath.fillRect_(Foundation.NSMakeRect(22.0, top + 6.0, W - 44.0, 1.0))
            tx, ts_ = 18.0, 54.0
            ty = top - 10.0 - ts_
            tilepath = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                Foundation.NSMakeRect(tx, ty, ts_, ts_), 13, 13)
            AppKit.NSGradient.alloc().initWithStartingColor_endingColor_(
                AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.16), AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.06)
            ).drawInBezierPath_angle_(tilepath, -90.0)
            AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, 0.14).setStroke()
            rim = AppKit.NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                Foundation.NSMakeRect(tx + 0.5, ty + 0.5, ts_ - 1, ts_ - 1), 12.5, 12.5)
            rim.setLineWidth_(1.0)
            rim.stroke()
            ea = {AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_(30.0)}
            estr = Foundation.NSString.stringWithString_(emoji_for(title))
            esz = estr.sizeWithAttributes_(ea)
            estr.drawAtPoint_withAttributes_(Foundation.NSMakePoint(tx + (ts_ - esz.width) / 2, ty + (ts_ - esz.height) / 2), ea)
            x = tx + ts_ + 14
            w = W - x - 20
            def line(text, font, color, y, h):
                Foundation.NSString.stringWithString_(text).drawInRect_withAttributes_(
                    Foundation.NSMakeRect(x, y, w, h),
                    {AppKit.NSFontAttributeName: font, AppKit.NSForegroundColorAttributeName: color,
                     AppKit.NSParagraphStyleAttributeName: para})
            line(title, AppKit.NSFont.systemFontOfSize_weight_(15.5, 0.6), white, ty + ts_ - 24.0, 21)
            line(card_texts(title, st, en, now)[1], AppKit.NSFont.systemFontOfSize_weight_(12.5, 0.4), soft, ty + 8.0, 17)


class Ticker2(AppKit.NSObject):
    """Selector target for notifications and timers (pyobjc blocks do not cover distributed notifications)."""
    def initWithOwner_(self, owner):
        self = objc.super(Ticker2, self).init()
        if self is not None:
            self.owner = owner
        return self

    def event_(self, note):
        self.owner.on_event(str(note.name()))

    def tick_(self, t):
        self.owner.on_tick()


class LockWidget:
    """Next event and battery ring under the clock on the lock screen.

    The window lives in a private SkyLight space that sits above the lock screen. That space and
    window are thrown away and rebuilt on every lock, unlock, screensaver and wake event, and a
    watchdog rebuilds them if the window ever goes missing while locked, so coming back from the
    screensaver to the lock screen always brings the widget back."""
    SIZE = (440.0, 80.0)
    CARD = (430.0, 98.0)
    CARD_TOP = 0.60            # top edge of the event card, as a fraction of the screen height
    TOP_FRAC = 0.257          # distance of the widget's top edge from the top of the screen, as a fraction of its height

    def __init__(self, get_events, log=None, fetch=None):
        self._get_events = get_events
        self._fetch = fetch
        self._log = log or (lambda m: None)
        try:
            self._sl = SkyLight()
        except Exception as e:
            self._sl = None
            self._log("lock widget: SkyLight unavailable: %r" % (e,))
        self._panel = None
        self._view = None
        self._space = None
        self._card = self._cardview = self._fx = None
        self._best = None
        self._bests = []
        self._target = Ticker2.alloc().initWithOwner_(self)
        dn = Foundation.NSDistributedNotificationCenter.defaultCenter()
        for n in ("com.apple.screenIsLocked", "com.apple.screenIsUnlocked", "com.apple.screensaver.didstart",
                  "com.apple.screensaver.didstop", "com.apple.screensaver.willstop"):
            dn.addObserver_selector_name_object_suspensionBehavior_(
                self._target, "event:", n, None, Foundation.NSNotificationSuspensionBehaviorDeliverImmediately)
        nc = AppKit.NSWorkspace.sharedWorkspace().notificationCenter()
        for n in (AppKit.NSWorkspaceScreensDidWakeNotification, AppKit.NSWorkspaceSessionDidBecomeActiveNotification,
                  AppKit.NSWorkspaceSessionDidResignActiveNotification, AppKit.NSWorkspaceDidWakeNotification):
            nc.addObserver_selector_name_object_(self._target, "event:", n, None)
        self._timer = Foundation.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            4.0, self._target, "tick:", None, True)
        Foundation.NSRunLoop.currentRunLoop().addTimer_forMode_(self._timer, Foundation.NSRunLoopCommonModes)
        self._ticks = 0
        self._cache = []
        self._weather = WeatherService(on_update=lambda: self._refresh() if self._view else None, log=self._log)
        Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(5.0, True, lambda _t: self._snap())
        self._anim_t = 0.0
        def _anim(_t):
            v = self._view
            if v is not None and v.batt and v.batt[1]:       # only animates while plugged in and the widget is up
                self._anim_t += 1 / 15.0
                v.phase = (self._anim_t / 2.6) % 1.0
                v.setNeedsDisplayInRect_(Foundation.NSMakeRect(0, 0, v.bounds().size.width, v.bounds().size.height))
        t_ = Foundation.NSTimer.timerWithTimeInterval_repeats_block_(1 / 15.0, True, _anim)
        Foundation.NSRunLoop.currentRunLoop().addTimer_forMode_(t_, Foundation.NSRunLoopCommonModes)

    @objc.python_method
    def _top_frac(self):
        v = Foundation.NSUserDefaults.standardUserDefaults().floatForKey_("UpNextLockTop")
        return v if 0.05 < v < 0.9 else self.TOP_FRAC

    @objc.python_method
    def _snap(self):
        evs = self._get_events()
        if not evs and self._fetch and not session_locked():
            try:
                evs = self._fetch()
            except Exception:
                evs = []
        if evs and not session_locked():
            self._cache = evs

    # ---- content
    @objc.python_method
    def _enabled(self):
        ud = Foundation.NSUserDefaults.standardUserDefaults()
        return ud.objectForKey_(LOCK_WIDGET_KEY) is None or ud.boolForKey_(LOCK_WIDGET_KEY)

    @objc.python_method
    def _next_event_lines(self):
        now = datetime.datetime.now()
        best = None
        cands = []
        evs = self._get_events() or []
        if evs:
            self._cache = evs                    # the calendar can come back empty while locked: keep the last good list
        else:
            evs = getattr(self, "_cache", [])
        if not evs and self._fetch:
            try:
                evs = self._fetch() or []
                if evs:
                    self._cache = evs
            except Exception as e:
                self._log("lock widget: fetch failed: %r" % (e,))
        if getattr(self, "_logged_n", None) != len(evs):
            self._logged_n = len(evs)
            self._log("lock widget: %d events (live list %s)" % (len(evs), "empty" if not self._get_events() else "ok"))
        for e in evs:
            if e.get("all_day") or e.get("reminder"):
                continue
            try:
                st = datetime.datetime.fromisoformat(e["start_dt"]); en = datetime.datetime.fromisoformat(e["end_dt"])
            except Exception:
                continue
            if en <= now:
                continue
            cands.append((st, en, e))
            if best is None or st < best[0]:
                best = (st, en, e)
        cands.sort(key=lambda c: c[0])
        self._bests = cands[:1]       # one event only; raise the 1 to show more rows (the card grows to fit)
        self._best = best
        if not best:
            return "Nothing planned", "-"
        st, en, e = best
        title = e.get("title") or "Event"
        clock = st.strftime("%-I:%M %p")
        def span(mins):
            mins = max(1, mins)
            return ("%dh %dm" % (mins // 60, mins % 60)) if mins >= 60 and mins % 60 else ("%dh" % (mins // 60) if mins >= 60 else "%dm" % mins)
        if st <= now:
            return "%s \u2022 %s \u2022 %s left" % (clock, title, span(int((en - now).total_seconds() / 60))), ""
        mins = int((st - now).total_seconds() / 60)
        if st.date() == now.date():
            return "%s \u2022 %s \u2022 in %s" % (clock, title, span(mins)), ""
        day = "Tomorrow" if st.date() == now.date() + datetime.timedelta(days=1) else st.strftime("%a")
        return "%s %s \u2022 %s" % (day, clock, title), ""

    @objc.python_method
    def _refresh(self):
        if not self._view:
            return
        self._view.batt = read_battery()
        self._next_event_lines()
        self._view.weather = self._weather.snapshot()
        self._view.event = ((self._bests[0][2].get("title") or "Event", self._bests[0][0], self._bests[0][1]) if self._bests else None)
        self._view.line1, self._view.line2 = "", "-"          # the line carries the battery only
        self._view.setNeedsDisplay_(True)
        if self._cardview is not None:
            now = datetime.datetime.now()
            rows = [(c[2].get("title") or "Event", c[0], c[1], now) for c in self._bests]
            self._cardview.info = rows or None
            if self._fx is not None:
                self._fx.setHidden_(not rows)
            self._cardview.setNeedsDisplay_(True)

    # ---- window and space
    @objc.python_method
    def _teardown(self):
        if self._panel is not None:
            try:
                self._panel.orderOut_(None)
                self._panel.close()
            except Exception:
                pass
        had_dbg = bool(getattr(self, "_dbg", []))
        for pn, sp in getattr(self, "_dbg", []):
            try:
                if pn is not None:
                    pn.orderOut_(None); pn.close()
            except Exception:
                pass
            if sp is not None:
                self._sl.drop_space(sp)
        self._dbg = []
        if self._space is not None and self._sl and self._panel is not None and not had_dbg:
            self._sl.drop_space(self._space)
        self._drop_card(self._card)
        self._panel = self._view = self._space = None
        self._card = self._cardview = self._fx = None

    @objc.python_method
    def _drop_card(self, card):
        if card is not None:
            try:
                card.orderOut_(None); card.close()
            except Exception:
                pass

    @objc.python_method
    def _build_cal(self):
        """Calibration: numbered bars down the screen; the number is the row centre as a fraction of the screen height."""
        sc = AppKit.NSScreen.screens()[0]
        f = sc.frame()
        sp = self._sl.make_space(400)
        self._dbg = [(None, sp)]
        for i, frac in enumerate([0.14, 0.17, 0.20, 0.23, 0.26, 0.29, 0.32, 0.35, 0.38, 0.41]):
            w, h = 150.0, 22.0
            x = f.origin.x + (f.size.width - w) / 2 + (-170.0 if i % 2 else 170.0)
            y = f.origin.y + f.size.height - f.size.height * frac - h / 2
            panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_screen_(
                Foundation.NSMakeRect(x, y, w, h), AppKit.NSWindowStyleMaskBorderless | (1 << 7),
                AppKit.NSBackingStoreBuffered, False, sc)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.9, 0.1, 0.1, 0.9))
            panel.setLevel_(1000)
            panel.setIgnoresMouseEvents_(True)
            panel.setReleasedWhenClosed_(False)
            tf = AppKit.NSTextField.labelWithString_("%.2f" % frac)
            tf.setTextColor_(AppKit.NSColor.whiteColor())
            tf.setFont_(AppKit.NSFont.boldSystemFontOfSize_(13.0))
            tf.setAlignment_(AppKit.NSTextAlignmentCenter)
            tf.setFrame_(Foundation.NSMakeRect(0, 2, w, 18))
            panel.contentView().addSubview_(tf)
            panel.orderFrontRegardless()
            self._sl.add_window(sp, panel.windowNumber())
            self._dbg.append((panel, None))
        self._panel = self._dbg[1][0]
        self._space = sp

    @objc.python_method
    def _build_debug(self):
        """Marker windows A to F at different space and window levels, to learn which ones show on the lock screen."""
        combos = [(400, 1000), (400, 2147483631), (1000, 1000), (10000, 1000), (2147483647, 1000), (2147483647, 2147483631)]
        sc = AppKit.NSScreen.screens()[0]
        f = sc.frame()
        self._dbg = []
        for i, (sl, wl) in enumerate(combos):
            w, h = 300.0, 30.0
            x = f.origin.x + (f.size.width - w) / 2
            y = f.origin.y + f.size.height - f.size.height * self.TOP_FRAC - 36.0 * (i + 1)
            panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_screen_(
                Foundation.NSMakeRect(x, y, w, h), AppKit.NSWindowStyleMaskBorderless | (1 << 7),
                AppKit.NSBackingStoreBuffered, False, sc)
            panel.setOpaque_(False)
            panel.setBackgroundColor_(AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.9, 0.1, 0.1, 1.0))
            panel.setLevel_(wl)
            panel.setIgnoresMouseEvents_(True)
            panel.setReleasedWhenClosed_(False)
            tf = AppKit.NSTextField.labelWithString_("%s  space %d  window %d" % ("ABCDEF"[i], sl, wl))
            tf.setTextColor_(AppKit.NSColor.whiteColor())
            tf.setFrame_(Foundation.NSMakeRect(8, 5, w - 16, 20))
            panel.contentView().addSubview_(tf)
            panel.orderFrontRegardless()
            sp = self._sl.make_space(sl)
            self._sl.add_window(sp, panel.windowNumber())
            self._dbg.append((panel, sp))
        self._panel = self._dbg[0][0]
        self._space = self._dbg[0][1]

    @objc.python_method
    def _build(self, fade=False):
        if not self._sl:
            return
        if Foundation.NSUserDefaults.standardUserDefaults().boolForKey_("UpNextLockCal"):
            return self._build_cal()
        if Foundation.NSUserDefaults.standardUserDefaults().boolForKey_("UpNextLockDebug"):
            return self._build_debug()
        sc = AppKit.NSScreen.screens()[0]          # the display that carries the menu bar and the lock clock
        f = sc.frame()
        self._built_geom = self._geom()
        w, h = self.SIZE
        x = f.origin.x + (f.size.width - w) / 2
        y = f.origin.y + f.size.height - f.size.height * self._top_frac() - h
        panel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_screen_(
            Foundation.NSMakeRect(x, y, w, h), AppKit.NSWindowStyleMaskBorderless | (1 << 7),
            AppKit.NSBackingStoreBuffered, False, sc)
        panel.setOpaque_(False)
        panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        panel.setHasShadow_(False)
        panel.setLevel_(1000)
        panel.setIgnoresMouseEvents_(True)
        panel.setReleasedWhenClosed_(False)
        panel.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                     | AppKit.NSWindowCollectionBehaviorStationary
                                     | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                                     | AppKit.NSWindowCollectionBehaviorIgnoresCycle)
        view = LockView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, w, h))
        panel.setContentView_(view)
        if fade:
            panel.setAlphaValue_(0.0)
        panel.orderFrontRegardless()
        self._panel, self._view = panel, view
        self._space = self._sl.make_space()
        self._sl.add_window(self._space, panel.windowNumber())
        # the event card: blurred glass with the card drawn on top, in the same space
        self._next_event_lines()
        self._built_rows = len(self._bests)
        cw = 300.0
        if self._bests:
            st_, en_, e_ = self._bests[0]
            t_, sub_ = card_texts(e_.get("title") or "Event", st_, en_, datetime.datetime.now())
            tw_ = max(Foundation.NSString.stringWithString_(t_).sizeWithAttributes_({AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_weight_(15.5, 0.6)}).width,
                      Foundation.NSString.stringWithString_(sub_).sizeWithAttributes_({AppKit.NSFontAttributeName: AppKit.NSFont.systemFontOfSize_weight_(12.5, 0.4)}).width)
            cw = max(300.0, min(self.CARD[0], 18 + 54 + 14 + tw_ + 30))
        ch = 24.0 + max(1, len(self._bests)) * LockCard.ROW
        card_top = f.size.height * self._top_frac() + 90.0          # directly under the battery line
        cpanel = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_screen_(
            Foundation.NSMakeRect(f.origin.x + (f.size.width - cw) / 2, f.origin.y + f.size.height - card_top - ch, cw, ch),
            AppKit.NSWindowStyleMaskBorderless | (1 << 7), AppKit.NSBackingStoreBuffered, False, sc)
        cpanel.setOpaque_(False)
        cpanel.setBackgroundColor_(AppKit.NSColor.clearColor())
        cpanel.setHasShadow_(False)
        cpanel.setLevel_(1000)
        cpanel.setIgnoresMouseEvents_(True)
        cpanel.setReleasedWhenClosed_(False)
        cpanel.setCollectionBehavior_(panel.collectionBehavior())
        box = AppKit.NSView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, cw, ch))
        cv = LockCard.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, cw, ch))
        fx = AppKit.NSVisualEffectView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, cw, ch))
        fx.setMaterial_(13)
        fx.setBlendingMode_(0)
        fx.setState_(1)
        fx.setWantsLayer_(True)
        fx.layer().setCornerRadius_(16.0)
        fx.layer().setMasksToBounds_(True)
        box.addSubview_(fx)
        box.addSubview_(cv)
        cpanel.setContentView_(box)
        if fade:
            cpanel.setAlphaValue_(0.0)
        cpanel.orderFrontRegardless()
        self._card, self._cardview, self._fx = cpanel, cv, fx
        self._sl.add_window(self._space, cpanel.windowNumber())
        self._refresh()
        panel.orderFrontRegardless()
        cpanel.orderFrontRegardless()
        if fade:
            def _go(ctx):
                ctx.setDuration_(0.7)
                panel.animator().setAlphaValue_(1.0)
                cpanel.animator().setAlphaValue_(1.0)
            AppKit.NSAnimationContext.runAnimationGroup_completionHandler_(_go, None)

    @objc.python_method
    def rebuild(self, why="", fade=True):
        sig = saver_signal()
        if sig != getattr(self, "_last_sig", None):
            self._last_sig = sig
            self._log("screensaver signal: %s (locked=%s, why=%s)" % (sig or "none", session_locked(), why))
        ok = session_locked() and self._enabled() and not sig
        old = None
        if ok and not fade and self._panel is not None and not getattr(self, "_dbg", []):
            old = (self._panel, self._space, self._card)          # silent swap: build the new one first, then drop the old one
            self._panel = self._view = self._space = None
            self._card = self._cardview = self._fx = None
        else:
            self._teardown()
        if ok:
            try:
                self._build(fade)
                self._log("lock widget: built (%s) %s" % (why, self._describe()))
            except Exception as e:
                self._log("lock widget: build failed (%s): %r" % (why, e))
        if old:
            try:
                old[0].orderOut_(None); old[0].close()
            except Exception:
                pass
            self._drop_card(old[2])
            self._sl.drop_space(old[1])

    @objc.python_method
    def _describe(self):
        """One line for the log: every display, which one the widget was built on, the pointer, and the lock UI's own windows."""
        try:
            scs = AppKit.NSScreen.screens()
            parts = []
            for i, sc in enumerate(scs):
                f = sc.frame()
                num = sc.deviceDescription().get("NSScreenNumber")
                parts.append("#%d id=%s %dx%d@(%d,%d)%s" % (i, num, f.size.width, f.size.height, f.origin.x, f.origin.y,
                                                         " menubar" if sc == AppKit.NSScreen.mainScreen() else ""))
            m = AppKit.NSEvent.mouseLocation()
            out = "displays[%s] pointer(%d,%d) built-on #0" % ("; ".join(parts), m.x, m.y)
            import ctypes
            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
            cg.CGWindowListCopyWindowInfo.restype = ctypes.c_void_p
            cg.CGWindowListCopyWindowInfo.argtypes = [ctypes.c_uint32, ctypes.c_uint32]
            cf.CFRelease.argtypes = [ctypes.c_void_p]
            raw = cg.CGWindowListCopyWindowInfo(1, 0)
            if raw:
                try:
                    lw = []
                    for w in objc.objc_object(c_void_p=raw):
                        if str(w.get("kCGWindowOwnerName") or "") == "loginwindow":
                            b = w["kCGWindowBounds"]
                            lw.append("L%d %dx%d@(%d,%d)" % (int(w.get("kCGWindowLayer") or 0), b["Width"], b["Height"], b["X"], b["Y"]))
                    out += " loginwindow[%s]" % ", ".join(lw[:8])
                finally:
                    cf.CFRelease(raw)
            return out
        except Exception as e:
            return "describe failed: %r" % (e,)

    @objc.python_method
    def _geom(self):
        """Where the display with the lock clock is and how big, plus how many displays: it changes while a Mac wakes."""
        try:
            scs = AppKit.NSScreen.screens()
            f = scs[0].frame()
            return (round(f.origin.x), round(f.origin.y), round(f.size.width), round(f.size.height), len(scs))
        except Exception:
            return None

    @objc.python_method
    def on_event(self, name):
        if name == "com.apple.screensaver.didstart":
            SAVER_FLAG[0] = True
        elif name in ("com.apple.screensaver.didstop", "com.apple.screensaver.willstop", "com.apple.screenIsUnlocked"):
            SAVER_FLAG[0] = False
        self._log("event %s (saver flag %s)" % (name.replace("com.apple.", ""), SAVER_FLAG[0]))
        if "Wake" in name or "BecomeActive" in name:
            # the displays are still settling when a Mac wakes, so a build made right away can sit in the wrong place;
            # build again once they have, as a silent swap (the same thing locking again does)
            for delay in (2.5, 6.0):
                Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
                    delay, False, lambda _t, n=name: self.rebuild(n + "+settled", fade=False) if (self._panel is not None and session_locked()) else None)
        # the lock state settles a moment after the notification, so look again shortly after as well
        self.rebuild(name)
        # the lock state can settle a moment after the notification: only build again if the first try left nothing up
        Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(
            0.8, False, lambda _t: self.rebuild(name + "+retry") if (self._panel is None and session_locked()) else None)

    @objc.python_method
    def on_tick(self):
        sig = saver_signal()
        if sig != getattr(self, "_last_sig", None):
            self._last_sig = sig
            self._log("screensaver signal: %s (locked=%s, tick)" % (sig or "none", session_locked()))
        locked = session_locked() and self._enabled() and not sig
        if not locked:
            if self._panel is not None:
                self._teardown()
            return
        alive = self._panel is not None and self._panel.isVisible() and self._space is not None
        if not alive:
            self.rebuild("watchdog")
            return
        if self._geom() != getattr(self, "_built_geom", None):
            self.rebuild("screen changed", fade=False)
            return
        self._ticks += 1
        self._refresh()
        rows = len(self._bests)
        if rows != getattr(self, "_built_rows", rows) or self._ticks % 60 == 0:
            self.rebuild("refresh", fade=False)   # the card needs a different size, or a rare full refresh to heal a dropped window


class Hotspot(AppKit.NSView):
    """Invisible click target over the notch. Also stands in for the status item button."""
    def initWithDelegate_(self, delegate):
        self = objc.super(Hotspot, self).init()
        if self is not None:
            self._delegate = delegate
        return self
    # hover: open after the pointer has rested on the notch for a moment, so a quick pass never opens it
    DWELL = 0.4
    def updateTrackingAreas(self):
        objc.super(Hotspot, self).updateTrackingAreas()
        for ta in list(self.trackingAreas()):
            self.removeTrackingArea_(ta)
        ta = AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(),
            AppKit.NSTrackingMouseEnteredAndExited | AppKit.NSTrackingActiveAlways | AppKit.NSTrackingInVisibleRect,
            self, None)
        self.addTrackingArea_(ta)
    _armed = True   # after a close, the pointer must leave the notch before hover can open it again
    @objc.python_method
    def install_tracking(self):
        """AppKit never asked for tracking areas on this view, so hover did nothing: add one explicitly."""
        for ta in list(self.trackingAreas()):
            self.removeTrackingArea_(ta)
        ta = AppKit.NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            self.bounds(),
            AppKit.NSTrackingMouseEnteredAndExited | AppKit.NSTrackingActiveAlways | AppKit.NSTrackingInVisibleRect,
            self, None)
        self.addTrackingArea_(ta)
    def mouseEntered_(self, event):
        self._cancel_dwell()
        if not self._armed:
            return
        self._delegate._host._active = self
        self._dwell = AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            self.DWELL, self, objc.selector(self.dwellFired_, signature=b'v@:@'), None, False)
    def mouseExited_(self, event):
        self._armed = True
        self._cancel_dwell()
    @objc.python_method
    def _cancel_dwell(self):
        t = getattr(self, '_dwell', None)
        if t is not None:
            t.invalidate()
            self._dwell = None
    def dwellFired_(self, timer):
        self._dwell = None
        d = self._delegate
        inside = Foundation.NSPointInRect(AppKit.NSEvent.mouseLocation(), self.window().frame())
        if inside and AppKit.NSEvent.pressedMouseButtons() == 0 and not d._pop.isShown():
            d.togglePopover_(self)
    def mouseDown_(self, event):
        self._cancel_dwell()
        self._delegate._host._active = self
        self._delegate.togglePopover_(self)
    def acceptsFirstMouse_(self, event): return True
    def setImage_(self, img): pass
    def setTitle_(self, t): pass


class NotchHost:
    """Acts like the status item and the popover, but hangs a panel from the top of whichever screen you hover."""
    HOT_LEVEL = 101

    def __init__(self, delegate, vc):
        self._delegate = delegate
        self._vc = vc
        self._shown = False
        self._monitor = None
        self._token = 0
        self._band = 34.0
        self._hots = []
        self._active = None
        self._over = False
        self._rearm = False        # after a close the pointer has to leave the notch before hover can open it again
        self._dwell = None
        self.rebuild_hotspots()
        mask = AppKit.NSEventMaskMouseMoved
        AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(mask, lambda ev: self._on_move())
        def local(ev):
            self._on_move()
            return ev
        AppKit.NSEvent.addLocalMonitorForEventsMatchingMask_handler_(mask, local)
        AppKit.NSNotificationCenter.defaultCenter().addObserverForName_object_queue_usingBlock_(
            AppKit.NSApplicationDidChangeScreenParametersNotification, None, None,
            lambda n: self.rebuild_hotspots())

        # the panel is built once at full size and never resized: only what is drawn inside it animates
        self._panel = NotchPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            Foundation.NSMakeRect(0, 0, POPOVER_W + 2 * NOTCH_TOP_R, MAX_POP_H + 34),
            AppKit.NSWindowStyleMaskBorderless | (1 << 7), AppKit.NSBackingStoreBuffered, False)
        self._panel.setOpaque_(False)
        self._panel.setBackgroundColor_(AppKit.NSColor.clearColor())
        self._panel.setHasShadow_(False)
        self._panel.setLevel_(self.HOT_LEVEL)
        self._panel.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                           | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary)
        self._box = NotchBox.alloc().init()
        self._clip = AppKit.NSView.alloc().init()          # reveals the page as the shape grows; the page itself never resizes
        self._clip.setWantsLayer_(True)
        self._clip.layer().setMasksToBounds_(True)
        self._clip.layer().setCornerRadius_(NOTCH_BOT_R - 6)
        vc.view().setAutoresizingMask_(0)
        self._clip.addSubview_(vc.view())
        self._box.addSubview_(self._clip)
        self._battery = BatteryView.alloc().initWithFrame_(Foundation.NSMakeRect(0, 0, 60, 34))
        self._battery.setAutoresizingMask_(0)
        self._box.addSubview_(self._battery)
        self._panel.setContentView_(self._box)
        self._hotkey_grace = False
        self._install_hotkey()

    # Ctrl+Space: show the panel for a few seconds. Carbon hot keys need no Accessibility or Input Monitoring permission.
    def _install_hotkey(self):
        try:
            import ctypes
            if Foundation.NSUserDefaults.standardUserDefaults().boolForKey_("UpNextNoHotkey"):
                return
            carbon = ctypes.CDLL("/System/Library/Frameworks/Carbon.framework/Carbon")
            class EventTypeSpec(ctypes.Structure):
                _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]
            class EventHotKeyID(ctypes.Structure):
                _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]
            carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
            target = carbon.GetApplicationEventTarget()
            HANDLER = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)
            def on_hotkey(_call, _event, _data):
                Foundation.NSOperationQueue.mainQueue().addOperationWithBlock_(self.hotkey_toggle)
                return 0
            self._hk_handler = HANDLER(on_hotkey)          # kept alive on self
            spec = EventTypeSpec(0x6B657962, 5)            # 'keyb', kEventHotKeyPressed
            carbon.InstallEventHandler.argtypes = [ctypes.c_void_p, HANDLER, ctypes.c_uint32, ctypes.POINTER(EventTypeSpec), ctypes.c_void_p, ctypes.c_void_p]
            carbon.InstallEventHandler(target, self._hk_handler, 1, ctypes.byref(spec), None, None)
            ref = ctypes.c_void_p()
            carbon.RegisterEventHotKey.argtypes = [ctypes.c_uint32, ctypes.c_uint32, EventHotKeyID, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)]
            st = carbon.RegisterEventHotKey(49, 0x1000, EventHotKeyID(0x5354554B, 1), target, 0, ctypes.byref(ref))   # space, control
            self._hk_ref = ref
            lock_log("hotkey Ctrl+Space registered (status %d)" % st)
        except Exception as e:
            lock_log("hotkey not available: %r" % (e,))

    def hotkey_toggle(self):
        if self._shown:
            self.performClose_(None)
            return
        pt = AppKit.NSEvent.mouseLocation()
        hp = None
        for h in self._hots:
            if Foundation.NSPointInRect(pt, h.screen().frame() if h.screen() is not None else h.frame()):
                hp = h
                break
        hp = hp or (self._hots[0] if self._hots else None)
        if hp is None:
            return
        self._active = hp.contentView()
        self._hotkey_grace = True                          # closes after 3 s unless the pointer comes to the panel
        self._delegate.togglePopover_(self._active)
        self._hotkey_grace = False

    def rebuild_hotspots(self):
        """One invisible hover target at the top centre of every screen: over the notch, or a thin strip where there is none."""
        if self._shown:
            self.performClose_(None)
        for hp in self._hots:
            hp.orderOut_(None)
        self._hots = []
        for sc in AppKit.NSScreen.screens():
            x, w, h = notch_rect(sc)
            top = sc.frame().origin.y + sc.frame().size.height
            hp = NotchPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                Foundation.NSMakeRect(x, top - h, w, h),
                AppKit.NSWindowStyleMaskBorderless | (1 << 7), AppKit.NSBackingStoreBuffered, False)
            hp.setOpaque_(False)
            hp.setBackgroundColor_(AppKit.NSColor.colorWithWhite_alpha_(0.0, 0.01))
            hp.setHasShadow_(False)
            hp.setLevel_(self.HOT_LEVEL)
            hp.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                      | AppKit.NSWindowCollectionBehaviorStationary
                                      | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary)
            btn = Hotspot.alloc().initWithDelegate_(self._delegate)
            btn.setFrame_(Foundation.NSMakeRect(0, 0, w, h))
            hp.setContentView_(btn)
            hp.orderFrontRegardless()
            self._hots.append(hp)
        self._active = self._hots[0].contentView() if self._hots else None

    # hover: rest the pointer on a hover target for DWELL seconds to open the panel
    def _hot_under_pointer(self):
        pt = AppKit.NSEvent.mouseLocation()
        for hp in self._hots:
            f = hp.frame()
            r = Foundation.NSMakeRect(f.origin.x - 2, f.origin.y - 1, f.size.width + 4, f.size.height + 4)   # a little slack, and the very top row counts
            if Foundation.NSPointInRect(pt, r):
                return hp
        return None

    def _on_move(self):
        hp = self._hot_under_pointer()
        if hp is None:
            self._over = False
            self._rearm = False
            if self._dwell is not None:
                self._dwell.invalidate(); self._dwell = None
            return
        if self._over or self._rearm or self._shown:
            return
        self._over = True
        def fire(t):
            self._dwell = None
            cur = self._hot_under_pointer()
            if cur is not None and not self._shown and AppKit.NSEvent.pressedMouseButtons() == 0:
                self._active = cur.contentView()
                self._delegate.togglePopover_(self._active)
        self._dwell = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(Hotspot.DWELL, False, fire)

    # status-item surface
    def button(self): return self._active

    # popover surface
    def isShown(self): return self._shown
    def setContentSize_(self, size): pass

    def _layout(self, W, H):
        """Battery sits in the band, in from the right; the page is placed by _apply as the shape grows."""
        self._battery.setFrame_(Foundation.NSMakeRect(W - NOTCH_TOP_R - 60.0 - 14.0, H - self._band, 60.0, self._band))
        gx = NOTCH_TOP_R + 14.0

    def _apply(self, k):
        box = self._box
        box.progress = k
        x0, y0, sw, sh, tr, br = box.geometry()
        cw, ch = max(0.0, sw - 2 * tr), max(0.0, sh - self._band)
        self._clip.setFrame_(Foundation.NSMakeRect(x0 + tr, y0, cw, ch))
        v = self._vc.view()
        W, H = box.bounds().size.width, box.bounds().size.height
        vw, vh = v.frame().size.width, v.frame().size.height
        # the page sits where it will finally rest and the clip only uncovers it, so nothing drifts while opening
        fx = NOTCH_TOP_R + ((W - 2 * NOTCH_TOP_R) - vw) / 2
        fy = (H - self._band) - vh
        v.setFrameOrigin_(Foundation.NSMakePoint(round(fx) - (x0 + tr), round(fy) - y0))   # whole points, so text stays sharp on 1x monitors
        a = max(0.0, min(1.0, (k - 0.55) / 0.35))
        self._battery.setAlphaValue_(a)
        box.setNeedsDisplay_(True)

    def refresh_battery(self):
        self._battery.set_info(read_battery())

    def _power_changed(self):
        b = read_battery()
        if not b:
            return
        pct, plugged = b
        self._battery.set_info(b)
        if plugged and not self._plugged:
            self._charge.show(pct)                       # charger just connected
        elif plugged and pct >= 100 and self._last_pct < 100:
            self._charge.show(pct)                       # charge just reached full
        elif not plugged and pct <= 20 and self._last_pct > 20:
            self._charge.show(pct, low=True)             # on battery and just dropped to 20%
        self._plugged = plugged
        self._last_pct = pct

    def start_charge_watch(self):
        b = read_battery()
        self._plugged = bool(b and b[1])
        self._last_pct = b[0] if b else 0
        self._charge = ChargePill(self)
        self._power_watch = watch_power(self._power_changed)
        self._power_poll = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(20.0, True, lambda _t: self._power_changed())

    def _animate(self, opening, tok, done):
        import time as _t
        t0 = _t.time()
        total = 0.36 if opening else 0.24
        holder = {}
        def step(_link):
            if tok != self._token:
                stop(); return
            u = min(1.0, (_t.time() - t0) / total)
            if opening:
                k = 1 - (1 - u) ** 4                       # quartic ease out: quick start, long soft landing
            else:
                k = 1 - (u * u * u * (u * (6 * u - 15) + 10))   # smootherstep back into the notch
            self._apply(k)
            if u >= 1.0:
                stop()
                if done: done()
        def stop():
            link = holder.pop('link', None)
            timer = holder.pop('timer', None)
            if link is not None: link.invalidate()
            if timer is not None: timer.invalidate()
        self._ticker = Ticker.alloc().initWithBlock_(step)
        # sync to the refresh rate of whichever display the panel is on
        if hasattr(self._box, 'displayLinkWithTarget_selector_'):
            link = self._box.displayLinkWithTarget_selector_(self._ticker, objc.selector(self._ticker.tick_, signature=b'v@:@'))
            link.addToRunLoop_forMode_(Foundation.NSRunLoop.mainRunLoop(), Foundation.NSRunLoopCommonModes)
            holder['link'] = link
        else:
            timer = Foundation.NSTimer.timerWithTimeInterval_repeats_block_(1.0 / 120.0, True, lambda t: step(None))
            Foundation.NSRunLoop.mainRunLoop().addTimer_forMode_(timer, Foundation.NSRunLoopCommonModes)
            holder['timer'] = timer

    def showRelativeToRect_ofView_preferredEdge_(self, rect, view, edge):
        win = view.window() if view is not None else None
        sc = (win.screen() if win is not None else None) or notch_screen()
        x, w, h = notch_rect(sc)
        band = screen_band(sc)
        f  = sc.frame()
        pw = POPOVER_W + 2 * NOTCH_TOP_R
        ph = MAX_POP_H + band
        top = f.origin.y + f.size.height
        self._token += 1
        self._band = band
        self._box.notch_w = w
        self._box.band = band
        self._box.edge = not has_notch(sc)
        self._box.progress = 0.0
        scale = float(sc.backingScaleFactor() or 2.0)
        snap = lambda v: round(v * scale) / scale          # land on whole device pixels, or the whole panel looks soft
        self._panel.setFrame_display_(Foundation.NSMakeRect(snap(x + w / 2 - pw / 2), snap(top - ph), pw, ph), False)   # notch_rect's x is already in screen coordinates
        for lay in (self._box.layer(), self._clip.layer(), self._vc.view().layer()):
            if lay is not None:
                lay.setContentsScale_(scale)
        self._vc.view().setNeedsDisplay_(True)
        self._layout(pw, ph)
        self.refresh_battery()
        self._apply(0.0)
        self._panel.setAlphaValue_(1.0)
        self._panel.orderFrontRegardless()
        self._panel.makeKeyWindow()
        self._shown = True
        try:   # every time it opens, start on today
            self._vc.view().evaluateJavaScript_completionHandler_(
                "if (typeof selectDateStr === 'function') { selectedDate = null; selectDateStr(fmtD(new Date())); }", None)
        except Exception:
            pass
        tap_haptic()
        self._animate(True, self._token, None)
        self._start_auto_hide()

        def outside(ev):
            pt = AppKit.NSEvent.mouseLocation()
            if not (Foundation.NSPointInRect(pt, self._panel.frame())
                    or any(Foundation.NSPointInRect(pt, hp.frame()) for hp in self._hots)):
                self.performClose_(None)
        self._monitor = AppKit.NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            AppKit.NSEventMaskLeftMouseDown | AppKit.NSEventMaskRightMouseDown, outside)

    AUTO_HIDE = 2.0   # seconds with the pointer away from the panel before it closes itself

    def _start_auto_hide(self):
        import time as _t
        if getattr(self, '_idle', None) is not None:
            self._idle.invalidate()
        last = [_t.time()]
        grace = [self._hotkey_grace]       # opened by the shortcut: 3 s to bring the pointer over, then the normal rule
        self._hotkey_grace = False
        def check(timer):
            if not self._shown:
                timer.invalidate(); self._idle = None; return
            pt = AppKit.NSEvent.mouseLocation()
            pp = self._delegate._prefs_pop
            if (pp is not None and pp.isShown()) or Foundation.NSPointInRect(pt, self._panel.frame()) or self._hot_under_pointer() is not None:
                last[0] = _t.time()            # still being used: keep it open
                grace[0] = False
            elif _t.time() - last[0] >= (3.0 if grace[0] else self.AUTO_HIDE):
                timer.invalidate(); self._idle = None
                self.performClose_(None)
        self._idle = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(0.25, True, check)

    def performClose_(self, sender):
        if getattr(self, '_idle', None) is not None:
            self._idle.invalidate(); self._idle = None
        if self._monitor is not None:
            AppKit.NSEvent.removeMonitor_(self._monitor)
            self._monitor = None
        if not self._shown:
            return
        self._shown = False
        self._rearm = self._hot_under_pointer() is not None
        self._over = False
        self._token += 1
        tok = self._token
        def done():
            if tok == self._token:
                self._panel.orderOut_(None)
        self._animate(False, tok, done)


UPDATE_REPO = "thepracticalobserver/Stub-Notch"
UPDATE_URL_PREFIX = "https://github.com/%s/releases/download/" % UPDATE_REPO


def app_version():
    """Version of the running app (the bundle's short version string); UpNextFakeVersion overrides it for testing."""
    fake = Foundation.NSUserDefaults.standardUserDefaults().stringForKey_("UpNextFakeVersion")
    if fake:
        return str(fake)
    try:
        v = Foundation.NSBundle.mainBundle().objectForInfoDictionaryKey_("CFBundleShortVersionString")
        return str(v) if v else "0"
    except Exception:
        return "0"


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4]) or (0,)


class Updater:
    """Looks for a newer release on GitHub and, on request, replaces the installed app with it and relaunches."""
    def __init__(self, log=None, on_change=None):
        self._log = log or (lambda m: None)
        self._on_change = on_change or (lambda: None)
        self.latest = None          # (version, dmg url) when a newer release exists
        self.busy = False
        self._t = None

    def start(self):
        ud = Foundation.NSUserDefaults.standardUserDefaults()
        if ud.boolForKey_("UpNextNoUpdateCheck"):
            return
        def auto(_t):
            last = ud.doubleForKey_("UpNextLastUpdateCheck")
            if datetime.datetime.now().timestamp() - last > 12 * 3600:
                self.check(False)
        Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(25.0, False, auto)
        self._t = Foundation.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(6 * 3600.0, True, auto)

    def _alert(self, title, text, buttons=("OK",)):
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        a = AppKit.NSAlert.alloc().init()
        a.setMessageText_(title)
        a.setInformativeText_(text)
        for b in buttons:
            a.addButtonWithTitle_(b)
        return int(a.runModal()) - 1000          # 0 for the first button

    def check(self, interactive):
        if self.busy:
            return
        import threading
        def work():
            try:
                import urllib.request
                req = urllib.request.Request("https://api.github.com/repos/%s/releases/latest" % UPDATE_REPO,
                                             headers={"User-Agent": "Stub-updater", "Accept": "application/vnd.github+json"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = json.loads(r.read().decode("utf-8"))
                tag = str(data.get("tag_name", ""))
                url = next((a.get("browser_download_url") for a in data.get("assets", []) if str(a.get("name", "")).endswith(".dmg")), None)
                err = None
            except Exception as e:
                tag, url, err = "", None, e
            Foundation.NSOperationQueue.mainQueue().addOperationWithBlock_(lambda: self._checked(interactive, tag, url, err))
        threading.Thread(target=work, daemon=True).start()

    @objc.python_method
    def _checked(self, interactive, tag, url, err):
        mine = app_version()
        if err is None:
            Foundation.NSUserDefaults.standardUserDefaults().setDouble_forKey_(datetime.datetime.now().timestamp(), "UpNextLastUpdateCheck")
        if err is not None or not url or not str(url).startswith(UPDATE_URL_PREFIX):
            self._log("update: check failed: %r" % (err or "no usable release",))
            if interactive:
                self._alert("Couldn't check for updates", "Check your connection and try again.")
            return
        newer = vtuple(tag) > vtuple(mine)
        self.latest = (tag.lstrip("v"), url) if newer else None
        self._on_change()
        self._log("update: running %s, latest %s%s" % (mine, tag, " (newer)" if newer else ""))
        if newer and interactive:
            if self._alert("Stub %s is available" % tag.lstrip("v"),
                           "You have %s. Stub will download the update, replace itself, and restart." % mine,
                           ("Update and restart", "Later")) == 0:
                self.install()
        elif not newer and interactive:
            self._alert("You're up to date", "Stub %s is the latest version." % mine)

    def install(self):
        if self.busy or not self.latest:
            return
        bundle = str(Foundation.NSBundle.mainBundle().bundlePath())
        if not bundle.endswith(".app") or "/Stub" not in bundle:
            self._alert("Can't update from here", "Updating only works from the installed Stub app.")
            return
        self.busy = True
        self._on_change()
        ver, url = self.latest
        import threading
        def work():
            import subprocess, tempfile, shutil, urllib.request
            tmp = tempfile.mkdtemp(prefix="stub-update-")
            mnt = os.path.join(tmp, "mnt")
            mounted = False
            try:
                dmg = os.path.join(tmp, "Stub.dmg")
                req = urllib.request.Request(url, headers={"User-Agent": "Stub-updater"})
                with urllib.request.urlopen(req, timeout=60) as r, open(dmg, "wb") as f:
                    shutil.copyfileobj(r, f)
                os.makedirs(mnt)
                subprocess.run(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noverify", "-mountpoint", mnt, dmg],
                               check=True, capture_output=True, timeout=120)
                mounted = True
                src = os.path.join(mnt, "Stub.app")
                if not os.path.isdir(src):
                    raise RuntimeError("the download has no Stub.app")
                staged = os.path.join(tmp, "Stub.app")
                subprocess.run(["/usr/bin/ditto", src, staged], check=True, capture_output=True, timeout=120)
                subprocess.run(["/usr/bin/hdiutil", "detach", "-quiet", mnt], capture_output=True, timeout=60)
                mounted = False
                script = os.path.join(tmp, "swap.sh")
                with open(script, "w") as f:
                    f.write("#!/bin/bash\nPID=$1; NEW=\"$2\"; DEST=\"$3\"\n"
                            "while kill -0 $PID 2>/dev/null; do sleep 0.3; done\n"
                            "rm -rf \"$DEST.old\"\n"
                            "if mv \"$DEST\" \"$DEST.old\" && cp -R \"$NEW\" \"$DEST\"; then rm -rf \"$DEST.old\"; "
                            "else rm -rf \"$DEST\"; mv \"$DEST.old\" \"$DEST\"; fi\n"
                            "xattr -dr com.apple.quarantine \"$DEST\" 2>/dev/null\n"
                            "open \"$DEST\"\n"
                            "rm -rf \"%s\"\n" % tmp)
                os.chmod(script, 0o755)
                subprocess.Popen(["/bin/bash", script, str(os.getpid()), staged, bundle], start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._log("update: swapping to %s" % ver)
                Foundation.NSOperationQueue.mainQueue().addOperationWithBlock_(lambda: AppKit.NSApplication.sharedApplication().terminate_(None))
            except Exception as e:
                self._log("update: install failed: %r" % (e,))
                if mounted:
                    subprocess.run(["/usr/bin/hdiutil", "detach", "-force", "-quiet", mnt], capture_output=True)
                shutil.rmtree(tmp, ignore_errors=True)
                def fail():
                    self.busy = False
                    self._on_change()
                    self._alert("Update failed", "Stub could not install the update. You can download it from github.com/%s/releases." % UPDATE_REPO)
                Foundation.NSOperationQueue.mainQueue().addOperationWithBlock_(fail)
        threading.Thread(target=work, daemon=True).start()


class HuddleDelegate(AppKit.NSObject):

    def applicationDidFinishLaunching_(self, _notif):
        self._store        = None
        self._icon_day     = None
        self._events       = []
        self._prefs_pop    = None
        self._prefs_wv     = None
        self._prefs_action = None

        ud = Foundation.NSUserDefaults.standardUserDefaults()
        if not ud.boolForKey_(LOGIN_ASKED_KEY):
            ud.setBool_forKey_(True, LOGIN_ASKED_KEY)
            set_login(True)
        else:
            # if the app was moved, re-register so the login item points at the new location
            here = str(Foundation.NSBundle.mainBundle().bundlePath())
            if ud.stringForKey_("UpNextLoginPath") != here and login_enabled():
                set_login(False)
                set_login(True)
        ud.setObject_forKey_(str(Foundation.NSBundle.mainBundle().bundlePath()), "UpNextLoginPath")

        self._vc = PopoverVC.alloc().init()
        self._vc.loadView()
        action_handler = ActionHandler.alloc().initWithDelegate_(self)
        self._vc.setActionHandler_(action_handler)

        if NOTCH_MODE:
            self._host = NotchHost(self, self._vc)
            self._si   = self._host
            self._pop  = self._host
            self._host.start_charge_watch()
            self._updater = Updater(log=lock_log, on_change=self.refreshPrefsPanel)
            UPDATER[0] = self._updater
            self._updater.start()
            self._lock = LockWidget(lambda: self._events, log=lock_log, fetch=lambda: fetch_month_events(self._store) if self._store else [])
            self._update_icon()
        else:
            self._si = AppKit.NSStatusBar.systemStatusBar().statusItemWithLength_(-1)
            self._update_icon()
            btn = self._si.button()
            btn.setTarget_(self)
            btn.setAction_(objc.selector(self.togglePopover_, signature=b'v@:@'))
            btn.sendActionOn_(AppKit.NSEventMaskLeftMouseUp | AppKit.NSEventMaskRightMouseUp)
            self._pop = AppKit.NSPopover.alloc().init()
            self._pop.setBehavior_(AppKit.NSPopoverBehaviorTransient)
            self._pop.setContentViewController_(self._vc)
            self._pop.setContentSize_(Foundation.NSMakeSize(POPOVER_W, MAX_POP_H))

        store = EventKit.EKEventStore.alloc().init()
        def handler(granted, error):
            if granted:
                self._store = store
        store.requestFullAccessToEventsWithCompletion_(handler)
        store.requestFullAccessToRemindersWithCompletion_(lambda granted, error: None)

        def warm(t):
            if self._store and not self._events:
                self._events = fetch_month_events(self._store)
            if NOTCH_MODE:
                self.showEvents()
        AppKit.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(2.5, False, warm)
        AppKit.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            30.0, self, objc.selector(self.timerFired_, signature=b'v@:@'), None, True)

    def applyAppearance_(self, mode):
        self._vc.show_events(self._events)

    @objc.python_method
    def _countdown_label(self):
        now = datetime.datetime.now()
        today_str = now.date().isoformat()
        upcoming = [e for e in self._events if e['date'] == today_str and not e.get('all_day') and not e.get('reminder')]
        if not upcoming:
            return None
        upcoming.sort(key=lambda e: e['start_dt'])
        for e in upcoming:
            start = datetime.datetime.fromisoformat(e['start_dt'])
            end   = datetime.datetime.fromisoformat(e['end_dt'])
            title = e['title'][:20] + ('…' if len(e['title']) > 20 else '')
            if start <= now <= end:
                rem = int((end - now).total_seconds() / 60)
                if rem <= 0:
                    continue
                return ("now", title, f"{rem}m left")
            if start > now:
                delta = int((start - now).total_seconds() / 60)
                if delta <= 30:
                    return ("soon", title, f"{delta}m")
                return None
        return None

    @objc.python_method
    def _update_icon(self):
        today = datetime.date.today()
        if today.day != self._icon_day:
            self._icon_day = today.day
            self._si.button().setImage_(make_menubar_icon(today.day))
        info = self._countdown_label()
        if info:
            state, title, time_str = info
            pill = make_pill_image(title, time_str, state)
            self._si.button().setImage_(pill)
            self._si.button().setTitle_("")
            self._icon_day = None  # force calendar icon refresh next tick
        else:
            self._si.button().setImage_(make_menubar_icon(today.day))
            self._si.button().setTitle_("")

    def showEvents(self):
        h = self._vc.show_events(self._events)
        self._pop.setContentSize_(Foundation.NSMakeSize(POPOVER_W, h))

    def showPrefsPanel(self):
        if self._prefs_pop is None:
            cfg = WebKit.WKWebViewConfiguration.alloc().init()
            self._prefs_action = PrefsActionHandler.alloc().initWithDelegate_(self)
            cfg.userContentController().addScriptMessageHandler_name_(
                self._prefs_action, "action")

            wv = WebKit.WKWebView.alloc().initWithFrame_configuration_(
                Foundation.NSMakeRect(0, 0, PREFS_W, PREFS_H), cfg)
            try:
                wv.setValue_forKey_(AppKit.NSColor.clearColor(), "backgroundColor")
                wv.setUnderPageBackgroundColor_(AppKit.NSColor.clearColor())
            except Exception:
                pass
            self._prefs_wv = wv

            vc = AppKit.NSViewController.alloc().init()
            vc.setView_(wv)

            pop = AppKit.NSPopover.alloc().init()
            pop.setContentViewController_(vc)
            pop.setAppearance_(AppKit.NSAppearance.appearanceNamed_(AppKit.NSAppearanceNameDarkAqua))
            pop.setContentSize_(Foundation.NSMakeSize(PREFS_W, PREFS_H))
            pop.setBehavior_(AppKit.NSPopoverBehaviorTransient)
            self._prefs_pop = pop

        self.refreshPrefsPanel()

        if NOTCH_MODE and getattr(self, '_host', None) is not None:
            g = self._host._battery
            self._prefs_pop.showRelativeToRect_ofView_preferredEdge_(g.bounds(), g, 1)
        else:
            btn = self._si.button()
            self._prefs_pop.showRelativeToRect_ofView_preferredEdge_(
                btn.bounds(), btn, 1)

    def closePrefsPanel(self):
        if self._prefs_pop and self._prefs_pop.isShown():
            self._prefs_pop.performClose_(None)

    def refreshPrefsPanel(self):
        if self._prefs_wv is None:
            return
        cals = calendar_choices(self._store) if self._store else []
        html = generate_prefs_html(load_appearance_mode(), cals)
        self._prefs_wv.loadHTMLString_baseURL_(html, None)

    def togglePopover_(self, sender):
        # if year view is open, close it and return
        if hasattr(self, '_year_win') and self._year_win and self._year_win.isVisible():
            self._year_win.orderOut_(None)
            return
        if self._pop.isShown():
            self._pop.performClose_(sender)
        else:
            if NOTCH_MODE:
                if not self._events and self._store:
                    self._events = fetch_month_events(self._store)
                self.showEvents()          # cached events (refreshed every 30 s): keeps the main thread free for the animation
                self._refresh_after_open()
            else:
                self._events = fetch_month_events(self._store) if self._store else []
                self.showEvents()
            btn = self._si.button()
            self._pop.showRelativeToRect_ofView_preferredEdge_(
                btn.bounds(), btn, 1)

    @objc.python_method
    @objc.python_method
    def _refresh_after_open(self):
        def later():
            if not self._store or not self._pop.isShown():
                return
            fresh = fetch_month_events(self._store)
            if fresh != self._events:
                self._events = fresh
                self.showEvents()
        AppKit.NSTimer.scheduledTimerWithTimeInterval_repeats_block_(1.0, False, lambda t: later())

    def menuPrefs_(self, sender):
        self.showPrefsPanel()

    def menuYearView_(self, sender):
        self.showYearView()

    @objc.python_method
    def showYearView(self):
        YEAR_W, YEAR_H = 780, 210
        if not hasattr(self, '_year_win') or self._year_win is None:
            sf = AppKit.NSScreen.mainScreen().frame()
            x  = sf.origin.x + (sf.size.width  - YEAR_W) / 2
            y  = sf.origin.y + (sf.size.height - YEAR_H) / 2 + 80
            win = AppKit.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
                Foundation.NSMakeRect(x, y, YEAR_W, YEAR_H),
                AppKit.NSWindowStyleMaskBorderless,
                AppKit.NSBackingStoreBuffered, False)
            win.setOpaque_(False)
            win.setBackgroundColor_(AppKit.NSColor.clearColor())
            win.setMovableByWindowBackground_(True)
            win.setHasShadow_(True)
            win.setLevel_(AppKit.NSStatusWindowLevel)
            win.setFloatingPanel_(True)
            win.setBecomesKeyOnlyIfNeeded_(True)
            wk_cfg = WebKit.WKWebViewConfiguration.alloc().init()
            wv = WebKit.WKWebView.alloc().initWithFrame_configuration_(
                Foundation.NSMakeRect(0, 0, YEAR_W, YEAR_H), wk_cfg)
            wv.setDrawsBackground_(False)
            wv.setValue_forKey_(AppKit.NSColor.clearColor(), "backgroundColor")
            wv.setWantsLayer_(True)
            wv.layer().setCornerRadius_(14.0)
            wv.layer().setMasksToBounds_(True)
            win.setContentView_(wv)
            self._year_win = win
            self._year_wv  = wv
        dark   = (body_class(load_appearance_mode()) == "dark")
        counts = fetch_year_counts(self._store) if self._store else {}
        html   = build_year_html(counts, datetime.date.today().year, dark)
        self._year_wv.loadHTMLString_baseURL_(html, None)
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        self._year_win.makeKeyAndOrderFront_(None)

    def menuRefresh_(self, sender):
        if self._store:
            self._events = fetch_month_events(self._store)
        self._update_icon()
        if self._pop.isShown():
            self.showEvents()

    def menuGetInfo_(self, sender):
        AppKit.NSApp.activateIgnoringOtherApps_(True)
        alert = AppKit.NSAlert.alloc().init()
        alert.setMessageText_("Stub")
        alert.setInformativeText_("Version 3.3\n© 2026 James Joice. All rights reserved.")
        alert.addButtonWithTitle_("OK")
        alert.runModal()

    def menuQuit_(self, sender):
        AppKit.NSApplication.sharedApplication().terminate_(None)

    def timerFired_(self, _timer):
        if NOTCH_MODE and hasattr(self, '_host'):
            self._host.refresh_battery()
        if self._store:
            self._events = fetch_month_events(self._store)
        self._update_icon()
        if self._pop.isShown() or NOTCH_MODE:
            self.showEvents()


if __name__ == "__main__":
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(1)
    delegate = HuddleDelegate.alloc().init()
    app.setDelegate_(delegate)
    app.run()

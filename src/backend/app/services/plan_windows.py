"""本机时间计划窗口，跨午夜按开始日计星期；不触发任何录制。"""
from datetime import datetime,timedelta


def windows(plan, now):
    if not plan['enabled']:return []
    if plan['mode']=='once':
        pairs=[(datetime.fromisoformat(plan['start']),datetime.fromisoformat(plan['end']))]
    else:
        pairs=[]
        for offset in range(-1,8):
            day=now.date()+timedelta(days=offset)
            if day.weekday() not in plan['weekdays']:continue
            begin=datetime.combine(day,datetime.strptime(plan['start'],'%H:%M').time())
            end=datetime.combine(day,datetime.strptime(plan['end'],'%H:%M').time())
            if end<=begin:end+=timedelta(days=1)
            pairs.append((begin,end))
    return sorted((b,e) for b,e in pairs if e>now)


def window_id(plan, begin):
    suffix=begin.isoformat() if plan['mode']=='once' else begin.date().isoformat()
    return f"{plan['id']}:{suffix}"


def next_window(plan, now, suppressed=()):
    return next(((b,e) for b,e in windows(plan,now) if window_id(plan,b) not in suppressed),None)


def plan_completed(plan, now):
    return plan["enabled"] and plan["mode"] == "once" and datetime.fromisoformat(plan["end"]) <= now


def plan_owns_rooms(plan, now):
    return plan["enabled"] and not plan_completed(plan, now)

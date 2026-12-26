import datetime
from zoneinfo import ZoneInfo
TZ=ZoneInfo('Asia/Shanghai')
def window(opened,days):
 if isinstance(days,bool) or not isinstance(days,int) or not 1<=days<=3650:raise ValueError('有效天数须为1至3650的整数')
 opened=int(opened);day=datetime.datetime.fromtimestamp(opened,TZ).date()+datetime.timedelta(days=1)
 starts=int(datetime.datetime.combine(day,datetime.time(),TZ).timestamp())
 return starts,starts+days*86400


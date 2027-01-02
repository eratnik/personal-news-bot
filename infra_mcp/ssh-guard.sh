#!/bin/sh
PATH=/usr/bin:/bin
export PATH
case "$SSH_ORIGINAL_COMMAND" in
  'grep '"'"'^VERSION_ID='"'"' /etc/os-release && uptime && cat /proc/loadavg') exec /bin/sh -c 'grep '"'"'^VERSION_ID='"'"' /etc/os-release && uptime && cat /proc/loadavg' ;;
  'grep -E '"'"'^(MemTotal|MemAvailable|SwapFree|SwapTotal):'"'"' /proc/meminfo') exec /bin/sh -c 'grep -E '"'"'^(MemTotal|MemAvailable|SwapFree|SwapTotal):'"'"' /proc/meminfo' ;;
  'df -Pk /storage') exec /bin/sh -c 'df -Pk /storage' ;;
  'cat /sys/class/thermal/thermal_zone0/temp') exec /bin/sh -c 'cat /sys/class/thermal/thermal_zone0/temp' ;;
  'systemctl show kodi.service -p ActiveState -p SubState -p NRestarts -p Result') exec /bin/sh -c 'systemctl show kodi.service -p ActiveState -p SubState -p NRestarts -p Result' ;;
  'test -r /storage/.kodi/temp/kodi.log && tail -n 500 /storage/.kodi/temp/kodi.log | awk '"'"'{s=tolower($0);e+=(s~/error/);w+=(s~/warning/);f+=(s~/fatal/)} END {print "lines",NR,"error",e+0,"warning",w+0,"fatal",f+0}'"'"'') exec /bin/sh -c 'test -r /storage/.kodi/temp/kodi.log && tail -n 500 /storage/.kodi/temp/kodi.log | awk '"'"'{s=tolower($0);e+=(s~/error/);w+=(s~/warning/);f+=(s~/fatal/)} END {print "lines",NR,"error",e+0,"warning",w+0,"fatal",f+0}'"'"'' ;;
  *) exit 126 ;;
esac

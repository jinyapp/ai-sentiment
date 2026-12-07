# Keep the machine out of sleep while a crawl batch is running.
#
# Why: the AC idle-sleep timeout on this box is 300 s. A scheduled task can now wake the
# machine (WakeToRun), but without this the machine falls back asleep ~5 minutes into a
# 3-hour full batch and the crawl breaks mid-run - which looks identical to "task never
# ran". SetThreadExecutionState is per-thread, so the calling script must stay alive for
# the whole batch: call Start-KeepAwake, run the crawler synchronously, then Stop-KeepAwake.
function Start-KeepAwake {
    if (-not ("AiSent.Power" -as [type])) {
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
namespace AiSent {
    public static class Power {
        [DllImport("kernel32.dll", SetLastError = true)]
        public static extern uint SetThreadExecutionState(uint esFlags);
        public const uint ES_CONTINUOUS = 0x80000000;
        public const uint ES_SYSTEM_REQUIRED = 0x00000001;
        public static bool Hold() {
            return SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED) != 0;
        }
        public static bool Release() {
            return SetThreadExecutionState(ES_CONTINUOUS) != 0;
        }
    }
}
'@ -ErrorAction Stop
    }
    return [AiSent.Power]::Hold()
}

function Stop-KeepAwake {
    try { return [AiSent.Power]::Release() } catch { return $false }
}
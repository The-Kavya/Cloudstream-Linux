package android.util;

public final class Log {
    private static void emit(String level, String tag, String msg, Throwable tr) {
        System.err.println("[" + level + "/" + tag + "] " + msg);
        if (tr != null) tr.printStackTrace(System.err);
    }
    public static int d(String tag, String msg) { emit("D", tag, msg, null); return 0; }
    public static int d(String tag, String msg, Throwable tr) { emit("D", tag, msg, tr); return 0; }
    public static int i(String tag, String msg) { emit("I", tag, msg, null); return 0; }
    public static int i(String tag, String msg, Throwable tr) { emit("I", tag, msg, tr); return 0; }
    public static int w(String tag, String msg) { emit("W", tag, msg, null); return 0; }
    public static int w(String tag, String msg, Throwable tr) { emit("W", tag, msg, tr); return 0; }
    public static int w(String tag, Throwable tr) { emit("W", tag, "", tr); return 0; }
    public static int e(String tag, String msg) { emit("E", tag, msg, null); return 0; }
    public static int e(String tag, String msg, Throwable tr) { emit("E", tag, msg, tr); return 0; }
    public static int v(String tag, String msg) { return 0; }
    public static String getStackTraceString(Throwable tr) {
        java.io.StringWriter sw = new java.io.StringWriter();
        if (tr != null) tr.printStackTrace(new java.io.PrintWriter(sw));
        return sw.toString();
    }
}

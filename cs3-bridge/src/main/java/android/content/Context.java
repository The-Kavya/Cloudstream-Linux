package android.content;

import java.io.File;

public class Context {
    private final File baseDir;

    public Context() {
        this(new File(System.getProperty(
            "cloudstream.data.dir",
            System.getProperty("user.home") + File.separator + ".local" + File.separator + "share" + File.separator + "cloudstream-linux"
        )));
    }

    public Context(File baseDir) {
        this.baseDir = baseDir;
        this.baseDir.mkdirs();
    }

    public Context getApplicationContext() {
        return this;
    }

    public File getFilesDir() {
        File f = new File(baseDir, "files");
        f.mkdirs();
        return f;
    }

    public File getCacheDir() {
        File f = new File(baseDir, "cache");
        f.mkdirs();
        return f;
    }

    public String getPackageName() {
        return "com.lagradost.cloudstream3";
    }

    public android.content.res.Resources getResources() {
        return new android.content.res.Resources();
    }

    public SharedPreferences getSharedPreferences(String name, int mode) {
        return SharedPreferences.Impl.forName(name);
    }

    public String getString(int resId) {
        return "";
    }

    public String getString(int resId, Object... formatArgs) {
        return "";
    }

    public static final int MODE_PRIVATE = 0;
}

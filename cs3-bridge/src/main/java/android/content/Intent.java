package android.content;

import android.net.Uri;

public class Intent {
    public static final String ACTION_VIEW = "android.intent.action.VIEW";
    private String action;
    private Uri data;
    public Intent() {}
    public Intent(String action) { this.action = action; }
    public Intent(String action, Uri uri) { this.action = action; this.data = uri; }
    public String getAction() { return action; }
    public Uri getData() { return data; }
    public Intent setData(Uri data) { this.data = data; return this; }
}

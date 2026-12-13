package android.app;

import android.content.Context;
import android.content.ContextWrapper;
import android.os.Bundle;

public class Activity extends ContextWrapper {
    public Activity() { super(new Context()); }
    public Activity(Context base) { super(base); }
    protected void onCreate(Bundle savedInstanceState) {}
    public void runOnUiThread(Runnable action) { if (action != null) action.run(); }
    public void finish() {}
}

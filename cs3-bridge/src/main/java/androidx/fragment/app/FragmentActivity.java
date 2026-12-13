package androidx.fragment.app;

import android.app.Activity;
import android.content.Context;

public class FragmentActivity extends Activity {
    private final FragmentManager fm = new FragmentManager();
    public FragmentActivity() { super(); }
    public FragmentActivity(Context base) { super(base); }
    public FragmentManager getSupportFragmentManager() { return fm; }
}

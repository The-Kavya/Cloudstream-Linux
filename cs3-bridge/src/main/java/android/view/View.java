package android.view;

import android.content.Context;

public class View {
    private final Context context;
    public View() { this.context = new Context(); }
    public View(Context context) { this.context = context; }
    public Context getContext() { return context; }
    public <T extends View> T findViewById(int id) { return null; }
}

package android.view;

import android.content.Context;

public class LayoutInflater {
    public static LayoutInflater from(Context context) { return new LayoutInflater(); }
    public View inflate(int resource, ViewGroup root, boolean attachToRoot) { return new View(); }
    public View inflate(int resource, ViewGroup root) { return new View(); }
}

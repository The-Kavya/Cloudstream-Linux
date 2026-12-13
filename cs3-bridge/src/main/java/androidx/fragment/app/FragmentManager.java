package androidx.fragment.app;

public class FragmentManager {
    public FragmentTransaction beginTransaction() {
        return new FragmentTransaction();
    }

    public Fragment findFragmentByTag(String tag) {
        return null;
    }

    public Fragment findFragmentById(int id) {
        return null;
    }
}

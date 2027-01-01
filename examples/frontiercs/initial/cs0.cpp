// Shelf packing: tallest pieces first, in rows, without rotation or reflection.
#include <bits/stdc++.h>
using namespace std;

int main() {
    int n;
    cin >> n;
    struct Piece { int id, minx, miny, w, h; };
    vector<Piece> pieces(n);
    long long area = 0;
    int widest = 1;
    for (int i = 0; i < n; i++) {
        int k;
        cin >> k;
        int x0 = INT_MAX, y0 = INT_MAX, x1 = INT_MIN, y1 = INT_MIN;
        while (k--) {
            int x, y;
            cin >> x >> y;
            x0 = min(x0, x), y0 = min(y0, y), x1 = max(x1, x), y1 = max(y1, y);
        }
        pieces[i] = {i, x0, y0, x1 - x0 + 1, y1 - y0 + 1};
        area += (long long)pieces[i].w * pieces[i].h;
        widest = max(widest, pieces[i].w);
    }
    sort(pieces.begin(), pieces.end(), [](const Piece& a, const Piece& b) { return a.h > b.h; });
    int width = max<int>(widest, ceil(sqrt((double)area)));
    vector<pair<int, int>> at(n);
    int x = 0, y = 0, shelf = 0, used = 0;
    for (auto& p : pieces) {
        if (x + p.w > width) y += shelf, x = 0, shelf = 0;
        at[p.id] = {x - p.minx, y - p.miny};
        x += p.w, shelf = max(shelf, p.h), used = max(used, x);
    }
    printf("%d %d\n", used, y + shelf);
    for (auto& [X, Y] : at) printf("%d %d 0 0\n", X, Y);
}

// The best single rectangle made of cells of a coarse grid.
#include <bits/stdc++.h>
using namespace std;

int main() {
    const int G = 20, SIZE = 5000;
    int n;
    cin >> n;
    vector<vector<int>> cell(G, vector<int>(G));
    for (int i = 0; i < 2 * n; i++) {
        int x, y;
        cin >> x >> y;
        cell[min(x / SIZE, G - 1)][min(y / SIZE, G - 1)] += i < n ? 1 : -1;
    }
    int best = INT_MIN, x0 = 0, x1 = 0, y0 = 0, y1 = 0;
    for (int a = 0; a < G; a++) {
        vector<int> column(G);
        for (int b = a; b < G; b++) {
            for (int y = 0; y < G; y++) column[y] += cell[b][y];
            for (int c = 0; c < G; c++)
                for (int d = c, sum = 0; d < G; d++)
                    if ((sum += column[d]) > best) best = sum, x0 = a, x1 = b, y0 = c, y1 = d;
        }
    }
    int l = x0 * SIZE, r = min((x1 + 1) * SIZE, 100000), t = y0 * SIZE, u = min((y1 + 1) * SIZE, 100000);
    printf("4\n%d %d\n%d %d\n%d %d\n%d %d\n", l, t, r, t, r, u, l, u);
}

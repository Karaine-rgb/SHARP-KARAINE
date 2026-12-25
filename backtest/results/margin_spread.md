# How Pinnacle spreads its 1X2 margin, and how it moves with the odds

Script: `backtest/margin_spread.py`. Chart: `margin_spread.png`.

**Words used.** Margin = sum of 1/odds minus 1. A pick's margin in *points* = its price-implied probability minus its true chance.
Pinnacle never publishes the split, so any figure "per pick" needs either a formula (what the dashboard does) or results. Sections
1 to 3 use results: how often picks at a given price actually won. "Fair move" = change in implied probability after removing a third of the margin.

## What was found

1. **The split is close to equal points.** Each pick carries about a third of the total margin, whatever its odds. An equal-percentage
   split is clearly rejected (z = 5.47). The dashboard's power formula and a plain "a third each" cannot be told apart (z = 0.07).
2. **Equal points means unequal cost.** One point is small on a favourite and large on a longshot: average loss 1.832% of stake at
   odds 1.5-2, 5.908% at 4-5, 24.105% above 10.
3. **The draw is the exception.** In balanced matches (favourite under 45%) draws came in 29.713% of the time against 29.277% priced,
   so the draw carries less margin there; with stronger favourites this reverses. The trend is significant overall (z = -3.77) but weak
   in 2012-17 alone (z = -1.60). Backing those draws still lost 1.900% (se 0.597).
4. **Odds move, the margin mostly does not.** A move is a transfer between picks. Per point a favourite gains, the opponent gives 0.737
   and the draw 0.263; per point an underdog gains, the opponent gives 1.238 and the draw *also gains* 0.238.
5. **The margin falls on its own schedule.** In our snapshots 62.6% of the total decline came at steps where the odds were still, 5.8% at limit increases.
6. **The move's direction leaves no trace in the closing price.** Picks that shortened and picks that drifted both carry about the normal margin
   at the close (slope +0.001, se 0.041). The closing price absorbs the whole move (slope +1.001 from the earlier price).
7. **League sets the size.** League alone explains 50.6% of closing-margin differences; adding year 59.4%; adding favourite strength 65.7%.

## Limits

- football-data.co.uk says its Pinnacle feed is unreliable from 23 July 2025, so sections 1 to 4 stop there. Pinnacle may price differently now.
- "Pre-match price" there is a Friday or Tuesday snapshot, not Pinnacle's opening line.
- Our snapshots are about 30 minutes apart. A brief widening during a move would be missed, and the first snapshot is not the true open.
- The longest odds are few (8,865 picks above 10), and several cuts of the data were looked at, so treat the draw result as probable, not settled.
- The handicap check in section 5 assumes a two-way handicap splits its margin in half. With other formulas the draw's figure ranges from
  -0.132 (power) to 1.265 (equal percentage), so it supports finding 3 only under that assumption.
- Why Pinnacle does this is not visible in prices. Nothing here identifies who is betting, and nothing here is a betting rule.

## One look at the live market (25 December 2026)

497 matches had a 1X2 price; 72 of the 73 leagues answered (England League 1 was refused by the server). Not part of the script. Median margin:
Premier League 4.021%, La Liga 4.612%, Serie A 4.656%, Championship 4.862%, League 2 6.121%, Algeria Ligue 2 10.484%, UAE Division 1 15.112%.
Across matches, margin = 15.166 - 1.511 x ln(limit), R2 0.468 (rank correlation -0.788). These are at mixed distances from kickoff.

# Script output

## 1. Where the margin sits, measured on results

156,201 matches, closing prices, mean margin 3.040%

| rule | log loss | worse than equal points by (x1000) | z |
|---|---|---|---|
| equal points (each pick a third) | 1.001719 | +0.0000 | +0.00 |
| power (this tool) | 1.001719 | +0.0007 | +0.07 |
| Shin | 1.001752 | +0.0329 | +3.11 |
| equal percentage | 1.001936 | +0.2172 | +5.47 |

spread exponent, all: -0.263 (se 0.131); 0 = equal points, 1 = equal percentage

spread exponent, 2012-17: -0.104 (se 0.264); 0 = equal points, 1 = equal percentage

spread exponent, 2018-25: -0.315 (se 0.152); 0 = equal points, 1 = equal percentage

| odds | picks | margin (points) | se | cost per stake (%) | se |
|---|---|---|---|---|---|
| 1-1.5 | 19,139 | 0.282 | 0.310 | 0.439 | 0.425 |
| 1.5-2 | 52,101 | 1.049 | 0.217 | 1.832 | 0.385 |
| 2-2.5 | 59,982 | 0.975 | 0.202 | 2.213 | 0.456 |
| 2.5-3 | 53,367 | 1.041 | 0.207 | 2.809 | 0.572 |
| 3-4 | 173,936 | 0.944 | 0.108 | 3.355 | 0.373 |
| 4-5 | 53,457 | 1.346 | 0.177 | 5.908 | 0.782 |
| 5-7 | 33,817 | 1.151 | 0.201 | 6.770 | 1.156 |
| 7-10 | 13,939 | 0.843 | 0.270 | 7.394 | 2.189 |
| 10-100 | 8,865 | 1.573 | 0.246 | 24.105 | 3.415 |

by outcome (points): home 1.107, draw 0.821, away 1.112

## 2. The draw and how balanced the match is

| sample | matches | slope per +10 points of favourite | z | balanced matches (favourite < 45%) | priced draw % | actual draw % | return on the draw % | se |
|---|---|---|---|---|---|---|---|---|
| all | 156,201 | -0.320 | -3.77 | 64,296 | 29.277 | 29.713 | -1.900 | 0.597 |
| 2012-17 | 65,757 | -0.216 | -1.60 | 27,161 | 29.179 | 29.656 | -1.325 | 0.925 |
| 2018-25 | 90,444 | -0.390 | -3.57 | 37,135 | 29.348 | 29.754 | -2.321 | 0.782 |
| top five leagues | 23,482 | -0.507 | -2.73 | 7,941 | 29.278 | 30.336 | +0.884 | 1.721 |
| other leagues | 132,719 | -0.277 | -2.86 | 56,355 | 29.276 | 29.625 | -2.293 | 0.637 |

## 3. How the margin moves with the odds (pre-match price to close)

97,642 matches; since 2018 the margin narrowed in 67.7% and widened in 32.2%

| biggest move (points) | matches | early margin % | closing margin % | change | change vs same league and year |
|---|---|---|---|---|---|
| <0.5 | 2,823 | 3.671 | 3.384 | -0.287 | +0.055 |
| 0.5-1 | 6,289 | 3.639 | 3.325 | -0.313 | +0.039 |
| 1-2 | 13,781 | 3.675 | 3.323 | -0.352 | +0.014 |
| 2-3 | 11,284 | 3.747 | 3.362 | -0.384 | +0.003 |
| 3-5 | 13,244 | 3.818 | 3.407 | -0.411 | -0.010 |
| >5 | 9,227 | 4.063 | 3.572 | -0.491 | -0.054 |

when a team shortens by 2+ points (all, n=43,302): of each point gained the opponent gives 0.953 and the draw +0.047

when a team shortens by 2+ points (the favourite shortens, n=24,622): of each point gained the opponent gives 0.737 and the draw +0.263

when a team shortens by 2+ points (the underdog shortens, n=18,680): of each point gained the opponent gives 1.238 and the draw -0.238

| pick's move | picks | margin in the closing price, from results (points) | se | equal-points rule expects |
|---|---|---|---|---|
| drifted >3 | 29,708 | 1.373 | 0.263 | 1.039 |
| drifted 1.5-3 | 36,746 | 1.074 | 0.230 | 1.005 |
| drifted 0.5-1.5 | 47,590 | 0.744 | 0.200 | 0.984 |
| steady | 64,294 | 0.673 | 0.174 | 0.968 |
| shortened 0.5-1.5 | 47,762 | 1.179 | 0.204 | 0.977 |
| shortened 1.5-3 | 37,377 | 1.119 | 0.235 | 0.997 |
| shortened >3 | 29,449 | 1.167 | 0.274 | 1.040 |

slope of (result minus fair closing probability) on the move: +0.001 (se 0.041)

slope of (result minus fair pre-match probability) on the move: +1.001 (se 0.041)

## 4. What sets the size of the closing margin (2018 on)

- league: explains 50.6%
- year: explains 8.7%
- favourite strength: explains 5.1%
- league + year: explains 59.4%
- league + year + favourite strength: explains 65.7%

closing margin versus the same league and year, by favourite's fair probability: (0.0, 0.4] -0.176, (0.4, 0.45] -0.142, (0.45, 0.5] -0.081, (0.5, 0.55] +0.009, (0.55, 0.6] +0.123, (0.6, 0.65] +0.211, (0.65, 0.7] +0.260, (0.7, 0.75] +0.334, (0.75, 0.8] +0.546, (0.8, 1.0] +0.522

median closing margin: E0 2.573, F1 2.610, SP1 2.629, D1 2.677, I1 2.683, E1 2.888, SC0 3.023, I2 3.044, P1 3.060, D2 3.069, MEX 3.105, USA 3.158, JPN 3.170, SP2 3.210, AUT 3.228, T1 3.234, N1 3.235, SWE 3.243, FIN 3.269, NOR 3.318, DNK 3.328, POL 3.341, BRA 3.399, E3 3.410, F2 3.431, E2 3.449, IRL 3.451, ARG 3.459, RUS 3.474, SWZ 3.530, B1 3.564, ROU 4.353, SC1 4.386, EC 4.516, G1 4.566, CHN 4.580, SC2 5.668, SC3 5.690

England Premier League median closing margin by year: 2012 2.100, 2013 2.064, 2014 2.023, 2015 2.035, 2016 2.040, 2017 2.052, 2018 2.096, 2019 2.638, 2020 2.662, 2021 2.349, 2022 2.366, 2023 2.689, 2024 2.958, 2025 2.948

## 5. Minute by minute, this tool's own exports

92 matches, 3,601 snapshots. Margin 4.174% at the first snapshot, 3.123% at the last; narrowed in 91 of 92, widened in 0

3,050 changes between snapshots. Margin cuts with the odds unmoved (under 0.1 points): -60.564 of a total -96.705 points (62.6%). At limit increases: -5.633 (5.8%)

| size of one move (points) | changes | mean margin change | widened >0.03 | narrowed >0.03 | limit cut | limit raised |
|---|---|---|---|---|---|---|
| <0.1 | 830 | -0.073 | 18.6% | 31.2% | 0.8% | 32.5% |
| 0.1-0.3 | 955 | -0.020 | 33.8% | 34.1% | 0.2% | 5.5% |
| 0.3-0.6 | 616 | -0.024 | 33.4% | 39.1% | 0.2% | 7.8% |
| 0.6-1 | 335 | -0.007 | 39.4% | 36.4% | 0.3% | 10.7% |
| 1-2 | 243 | -0.004 | 37.4% | 35.4% | 1.6% | 15.2% |
| >2 | 71 | +0.011 | 40.8% | 31.0% | 1.4% | 26.8% |

| explains the margin | across matches | within a match |
|---|---|---|
| limit | 51.9% | 41.9% |
| time to kickoff (log hours) | 19.9% | 48.4% |
| both | 53.5% | 49.0% |

the dashboard's share-of-margin figure (power formula) by the pick's fair probability: 0-15%: 29.407 / 35.895 / 48.002; 15-25%: 31.575 / 34.250 / 41.061; 25-35%: 32.172 / 33.220 / 35.885; 35-50%: 32.822 / 33.624 / 34.213; 50-60%: 31.742 / 32.479 / 33.141; 60-90%: 21.783 / 28.608 / 31.835 (min / mean / max)

Handicap check, 2,681 snapshots of 73 matches with both 0.5 lines: 1X2 price minus the same bet's handicap price: home -0.110, away -0.153 points. Handicap-implied 1X2 margin: home 1.508, draw 0.339, away 1.524

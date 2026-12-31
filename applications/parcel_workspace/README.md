# Compare parcel prices with two workspace members

`quote` prints the cost in cents of combining the parcels into one shipment.
`compare` also prints the cost of sending them separately and the saving.
Enter one positive weight in grams per line, up to 4,294,967,295 per parcel.
An empty shipment costs zero. An invalid weight exits with status 2
without printing a partial quote.

Run these commands from this directory with the repository launcher.

```sh
../../crank workspace lock --check
../../crank workspace check
printf '250\n500\n300\n' | ../../crank run quote/main.crk
printf '250\n500\n300\n' | ../../crank run compare/main.crk
../../crank test shipping/manifest.crk
../../crank test rates/postage.crk
```

The first kilogram costs 500 cents and each additional started kilogram
costs 125. The tools print the following results for 1,050 grams.

```text
625
separate 1500 together 625 saved 875
```

## Move the mapping without changing a pin

Both members import `shipping:manifest` to read the weights and
`rates:postage` to price the combined shipment. Only
[shipping](shipping/crank.toml) declares where to find `rates`.
Each member controls its own permissions. Only its entry may read or print.

To try the migration, copy this whole directory and add the repository root
to PATH. Work in the copy. Start by reproducing the direct configuration.
In both [quote](quote/crank.toml) and [compare](compare/crank.toml),
replace the `[collections]` and `[resolution]` sections with this table.
Keep the other sections.

```toml
[collections]
shipping = "../shipping"
rates = "../rates"
```

Run `crank workspace lock --check`. Both locks should still be current.
Inspect `crank lock --graph quote` and confirm that shipping resolves
the same rates directory. Remove the rates line from quote and restore
its opt-in setting.

```toml
[resolution]
transitive = true
```

Run the workspace lock check again before migrating compare the same way.
The two members can migrate independently. Paths resolve from each
declaring manifest, so the final graph has the same inputs as the direct
configuration. Copying all four directories together preserves those paths.

## Repair a mapping and review a price change

In the migrated copy, change `../rates` in `shipping/crank.toml` to
`../absent`. Both members now fail the lock check. Restore the mapping
and repeat the check. No lock needs to be rewritten.

Next change `EXTRA_KG` in `rates/postage.crk` from 125 to 150.
Both members now report stale pins. Review the price change, then run

```sh
crank lock shipping
crank lock quote
crank workspace lock --check --member quote
printf '250\n500\n300\n' | crank run quote/main.crk
```

The quote is now 650. Shipping has its own lock for standalone tests.
Neither update approves the new price for compare, which still reports
E802 on a run. Accept the new price there with `crank lock compare`,
then repeat `crank workspace lock --check`. The saving is now 850 cents.

The [integration test](../../tests/test_parcel_workspace.py) keeps a
compiler session open across these edits and moves the workspace before
running both tools again. See [local dependencies](../../docs/guides/local-dependencies.md#use-transitive-local-roots)
for the resolution rules.

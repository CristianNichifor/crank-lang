# Quote a shipment from a pinned rate table

The client sends three parcel weights to a local package. Shipping costs
500 cents for the first kilogram and 125 cents per additional started
kilogram. An empty shipment costs nothing. The calculation reads a borrowed
slice of grams, with checked 64-bit arithmetic and no heap storage.
Only the client may print the quote.

From this directory, run the checked-in pair with the repository launcher.

```sh
../../crank run
../../crank test --backend all
../../crank test rates/shipping.crk --backend all
```

The client prints `625` for 1,050 grams. The tests cover the empty and
exact kilogram boundaries.

## Rebuild outside the checkout

From the repository root, create a fresh installation and place the
packages side by side. These commands require Python, Git and Clang.

```sh
work=$(mktemp -d)
python3 scripts/install.py "$work/tools"
cp -R applications/package_client/rates "$work/rates"
"$work/tools/crank" new "$work/quote"
cp applications/package_client/main.crk "$work/quote/main.crk"
cd "$work/quote"
../tools/crank add rates --path ../rates
../tools/crank lock --check
../tools/crank run
../tools/crank build --target native --native-artifact exe -o bin
./bin/program
```

The pin records a relative path. Copy the two package directories together
to reproduce the build offline with the same toolchain. Preserve the client
manifest and lockfile. No fetch step is needed.

In `../rates/shipping.crk`, change the per-kilogram surcharge from 125 to
150. The next run fails with E802. Review the change before updating.

```sh
../tools/crank add rates --path ../rates --update
../tools/crank run
```

The new quote is `650`. Update the expected surcharge in the client test
after accepting the new price. Adding a print inside the library and
updating the pin still fails with E410. The client's output grant belongs
only to the client.

The [integration test](../../tests/test_package_client.py) exercises these
cases in temporary directories. See [local dependencies](../../docs/guides/local-dependencies.md)
for pin updates and permission checks.

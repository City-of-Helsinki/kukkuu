import { Selector } from "testcafe";

export async function selectAutocompleteOption(
  t: TestController,
  fieldSelector: Selector,
  searchText: string
) {
  const searchInput = Selector(
    ".select2-container--open .select2-search__field"
  ).filterVisible();
  const option = Selector(
    '.select2-container--open .select2-results__option[role="option"]'
  )
    .filterVisible()
    .withText(searchText);

  await t
    .click(fieldSelector)
    .typeText(searchInput, searchText, { replace: true })
    .click(option);
}

export default selectAutocompleteOption;
